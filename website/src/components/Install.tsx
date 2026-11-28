import { useEffect, useRef, useState } from "react";
import { Check, Copy, Terminal } from "lucide-react";
import { Button } from "./ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "./ui/tabs";

const methods = [
  {
    name: "Cargo",
    prerequisite: "With a stable Rust toolchain and a POSIX shell",
    commands: [
      "cargo install japka",
      'export DOCUMENT_ROOT="$(mktemp -d)"',
      'echo "Hello from Japka" > "$DOCUMENT_ROOT/index.html"',
      "japka config test && japka",
    ],
    result: "Hello from Japka",
  },
  {
    name: "Docker",
    prerequisite: "With Docker running on your machine",
    commands: [
      "docker run --rm -p 127.0.0.1:8080:8080 \\",
      "  ghcr.io/japka-rs/japka:latest",
    ],
    result: "HTML containing “Japka is running”",
  },
];

function Commands({ lines }: { lines: string[] }) {
  const [feedback, setFeedback] = useState("Copy");
  const reset = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(reset.current), []);
  async function copy() {
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      setFeedback("Copied");
    } catch {
      setFeedback("Select to copy");
    }
    clearTimeout(reset.current);
    reset.current = setTimeout(() => setFeedback("Copy"), 2200);
  }
  return (
    <div className="command-block">
      <pre tabIndex={0}>
        <code>{lines.join("\n")}</code>
      </pre>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="copy"
        onClick={copy}
      >
        {feedback === "Copied" ? <Check size={14} /> : <Copy size={14} />}
        <span aria-live="polite">{feedback}</span>
      </Button>
    </div>
  );
}

export default function Install() {
  return (
    <Tabs defaultValue="Cargo" className="install">
      <div className="terminal-bar">
        <span>
          <Terminal size={17} aria-hidden="true" /> Terminal
        </span>
        <TabsList aria-label="Installation method" className="method-list">
          {methods.map(({ name }) => (
            <TabsTrigger value={name} key={name}>
              {name}
            </TabsTrigger>
          ))}
        </TabsList>
      </div>
      {methods.map(({ name, prerequisite, commands, result }) => (
        <TabsContent key={name} value={name} className="terminal-body">
          <p>{prerequisite}</p>
          <Commands lines={commands} />
          <p>Check from a second terminal</p>
          <Commands lines={["curl --fail http://127.0.0.1:8080/"]} />
          <div className="response">
            <span>Expected response</span>
            <code>{result}</code>
          </div>
        </TabsContent>
      ))}
    </Tabs>
  );
}
