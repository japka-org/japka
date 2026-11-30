import { useEffect, useRef, useState } from "react";
import { Check, Copy, Terminal } from "lucide-react";
import { Button } from "./ui/button";
import { Card } from "./ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "./ui/tabs";

const methods = [
  {
    name: "Cargo",
    prerequisite: "Use a stable Rust toolchain and a POSIX shell.",
    commands: [
      "cargo install --locked japka",
      'export DOCUMENT_ROOT="$(mktemp -d)"',
      'echo "Hello from Japka" > "$DOCUMENT_ROOT/index.html"',
      "japka config test && japka",
    ],
    result: "Hello from Japka",
  },
  {
    name: "Docker",
    prerequisite: "Start Docker, then run the Docker Hub image below. For GHCR, use ghcr.io/japka-org/japka:latest.",
    commands: [
      "docker run --rm -p 127.0.0.1:8080:8080 \\",
      "  japka/japka",
    ],
    result: "HTML containing “Japka is running”",
  },
];

function Commands({
  lines,
  label = "Copy",
}: {
  lines: string[];
  label?: string;
}) {
  const [feedback, setFeedback] = useState(label);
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
    reset.current = setTimeout(() => setFeedback(label), 2200);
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

export default function Install({
  prompt,
  indexUrl,
  prerequisitesUrl,
}: {
  prompt: string;
  indexUrl: string;
  prerequisitesUrl: string;
}) {
  return (
    <Tabs defaultValue="Cargo" asChild>
      <Card className="install gap-0 py-0">
        <div className="terminal-bar">
          <span>
            <Terminal size={17} aria-hidden="true" /> Quickstart
          </span>
          <TabsList aria-label="Installation method" className="method-list">
            {methods.map(({ name }) => (
              <TabsTrigger value={name} key={name}>
                {name}
              </TabsTrigger>
            ))}
            <TabsTrigger value="agent">AI agent</TabsTrigger>
          </TabsList>
        </div>
        {methods.map(({ name, prerequisite, commands, result }) => (
          <TabsContent key={name} value={name} className="terminal-body">
            <p>
              {prerequisite}
              {name === "Cargo" && (
                <> See the <a href={prerequisitesUrl}>native build prerequisites</a>.</>
              )}
            </p>
            <Commands lines={commands} />
            <p>Check from a second terminal</p>
            <Commands lines={["curl --fail http://127.0.0.1:8080/"]} />
            <div className="response">
              <span>Expected response</span>
              <code>{result}</code>
            </div>
          </TabsContent>
        ))}
        <TabsContent value="agent" className="terminal-body agent-setup">
          <p>Paste this prompt into your coding agent.</p>
          <Commands lines={[prompt]} label="Copy prompt" />
          <Button
            asChild
            variant="link"
            className="agent-index h-auto whitespace-normal p-0"
          >
            <a href={indexUrl}>Read the agent documentation index</a>
          </Button>
        </TabsContent>
      </Card>
    </Tabs>
  );
}
