use cap_std::{
    ambient_authority,
    fs::{Dir, OpenOptions},
};
use std::{
    fs,
    future::{Future, Ready, ready},
    io,
    path::{Path, PathBuf},
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
    time::SystemTime,
};
use tokio::io::{AsyncRead, AsyncSeek, ReadBuf};
use tower_http::services::{
    ServeDir,
    fs::{Backend, DefaultServeDirFallback, File, Metadata},
};

pub(crate) struct StaticRoot {
    path: PathBuf,
    dir: Dir,
}

impl StaticRoot {
    pub(crate) fn new(path: PathBuf) -> io::Result<Self> {
        let dir = Dir::open_ambient_dir(&path, ambient_authority())?;
        Ok(Self { path, dir })
    }

    pub(crate) fn service(self: &Arc<Self>, chunk: usize) -> StaticDir {
        ServeDir::with_backend(&self.path, RootBackend(self.clone())).with_buf_chunk_size(chunk)
    }

    pub(crate) fn path(&self) -> &Path {
        &self.path
    }

    fn relative<'a>(&self, path: &'a Path) -> io::Result<&'a Path> {
        let relative = path.strip_prefix(&self.path).map_err(|_| missing())?;
        if relative.as_os_str().is_empty() {
            Ok(Path::new("."))
        } else {
            Ok(relative)
        }
    }

    fn within<T>(&self, path: &Path, lookup: impl Fn(&Path) -> io::Result<T>) -> io::Result<T> {
        let relative = self.relative(path)?;
        match lookup(relative) {
            Err(error) if error.kind() == io::ErrorKind::PermissionDenied => {
                // Capabilities reject absolute symlinks. Resolve those for
                // compatibility and retry only through the pinned directory.
                let canonical = path.canonicalize().map_err(|_| missing())?;
                let resolved = self.relative(&canonical)?;
                if resolved == relative {
                    return Err(error);
                }
                lookup(resolved)
            }
            result => result,
        }
    }

    pub(crate) fn open(&self, path: &Path) -> io::Result<(fs::File, fs::Metadata)> {
        let mut options = OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use cap_std::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NONBLOCK);
        }
        let file = self
            .within(path, |relative| self.dir.open_with(relative, &options))?
            .into_std();
        let meta = file.metadata()?;
        if !(meta.is_file() || meta.is_dir()) {
            return Err(missing());
        }
        Ok((file, meta))
    }
}

fn missing() -> io::Error {
    io::Error::from(io::ErrorKind::NotFound)
}

pub(crate) type StaticDir = ServeDir<DefaultServeDirFallback, RootBackend>;

#[derive(Clone)]
pub(crate) struct RootBackend(Arc<StaticRoot>);

type IoFuture<T> = Pin<Box<dyn Future<Output = io::Result<T>> + Send>>;

impl Backend for RootBackend {
    type File = RootFile;
    type Metadata = RootMetadata;
    type OpenFuture = IoFuture<RootFile>;
    type MetadataFuture = IoFuture<RootMetadata>;

    fn open(&self, path: PathBuf) -> Self::OpenFuture {
        let root = self.0.clone();
        Box::pin(async move {
            let (file, metadata) = tokio::task::spawn_blocking(move || root.open(&path))
                .await
                .map_err(io::Error::other)??;
            if !metadata.is_file() {
                return Err(missing());
            }
            Ok(RootFile {
                file: tokio::fs::File::from_std(file),
                metadata: RootMetadata(cap_std::fs::Metadata::from_just_metadata(metadata)),
            })
        })
    }

    fn metadata(&self, path: PathBuf) -> Self::MetadataFuture {
        let root = self.0.clone();
        Box::pin(async move {
            tokio::task::spawn_blocking(move || {
                let meta = root.within(&path, |relative| root.dir.metadata(relative))?;
                if !(meta.is_file() || meta.is_dir()) {
                    return Err(missing());
                }
                Ok(RootMetadata(meta))
            })
            .await
            .map_err(io::Error::other)?
        })
    }
}

#[derive(Clone)]
pub(crate) struct RootMetadata(cap_std::fs::Metadata);

impl Metadata for RootMetadata {
    fn is_dir(&self) -> bool {
        self.0.is_dir()
    }
    fn modified(&self) -> io::Result<SystemTime> {
        self.0.modified().map(|modified| modified.into_std())
    }
    fn len(&self) -> u64 {
        self.0.len()
    }
}

pub(crate) struct RootFile {
    file: tokio::fs::File,
    metadata: RootMetadata,
}

impl AsyncRead for RootFile {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.file).poll_read(cx, buf)
    }
}

impl AsyncSeek for RootFile {
    fn start_seek(mut self: Pin<&mut Self>, position: io::SeekFrom) -> io::Result<()> {
        Pin::new(&mut self.file).start_seek(position)
    }

    fn poll_complete(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<u64>> {
        Pin::new(&mut self.file).poll_complete(cx)
    }
}

impl File for RootFile {
    type Metadata = RootMetadata;
    type MetadataFuture<'a> = Ready<io::Result<RootMetadata>>;

    fn metadata(&self) -> Self::MetadataFuture<'_> {
        ready(Ok(self.metadata.clone()))
    }
}
