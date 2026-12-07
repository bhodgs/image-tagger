import { Terminal } from "@bhodgson/design-system";
import { useEffect, useRef, useState } from "preact/hooks";

type LineState = "active" | "done" | "failed";

export type LogLine = {
  id: number;
  text: string;
  state: LineState;
  step: boolean;
  started: number;
  ended?: number;
};

const coldStartSteps = [
  { after: 3, text: "The GPU is asleep. Asking Modal for an L4…" },
  {
    after: 7,
    text: "Restoring Amos from a memory snapshot: 19 GB of weights, straight back into GPU memory",
  },
  {
    after: 30,
    text: "Still waking. The first start after a deploy rebuilds the snapshot, which takes about a minute and a half",
  },
  { after: 100, text: "Amos is being very thorough. Hang tight" },
];

const idleSeconds = 15;
const spinner = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏";

export function useRunLog() {
  const [lines, setLines] = useState<LogLine[]>([]);
  const nextId = useRef(0);
  const lastAnswer = useRef(-Infinity);

  const add = (text: string, step = false) => {
    const id = nextId.current++;
    setLines((current) => [
      ...current,
      { id, text, step, state: "active", started: performance.now() },
    ]);
    return id;
  };

  const end = (id: number, state: LineState, text?: string) =>
    setLines((current) =>
      current.map((line) =>
        line.id === id
          ? {
              ...line,
              state,
              text: text ?? line.text,
              ended: performance.now(),
            }
          : line,
      ),
    );

  const watchColdStart = () => {
    const mayBeAsleep =
      performance.now() - lastAnswer.current > idleSeconds * 1000;
    let current: number | undefined;
    const timers = mayBeAsleep
      ? coldStartSteps.map(({ after, text }) =>
          setTimeout(() => {
            if (current !== undefined) {
              end(current, "done");
            }
            current = add(text, true);
          }, after * 1000),
        )
      : [];

    return (succeeded: boolean) => {
      timers.forEach(clearTimeout);
      if (current !== undefined) {
        end(current, succeeded ? "done" : "failed");
      }
      if (succeeded) {
        lastAnswer.current = performance.now();
      }
      return current !== undefined;
    };
  };

  return { lines, add, end, watchColdStart, clear: () => setLines([]) };
}

export function RunLog({
  lines,
  command,
}: {
  lines: readonly LogLine[];
  command: string;
}) {
  const [now, setNow] = useState(performance.now());
  const active = lines.some(({ state }) => state === "active");

  useEffect(() => {
    if (!active) {
      return;
    }
    const timer = setInterval(() => setNow(performance.now()), 100);
    return () => clearInterval(timer);
  }, [active]);

  return (
    <Terminal cwd="image-tagger" command={command}>
      <ol class="flex flex-col gap-1" aria-live="polite">
        {lines.map((line) => (
          <li
            key={line.id}
            class={line.step ? "flex gap-2 pl-6" : "flex gap-2"}
          >
            <span aria-hidden="true" class={glyphClass[line.state]}>
              {glyph(line.state, now)}
            </span>
            <span class="min-w-0 break-words">
              {line.text}{" "}
              <span class="text-muted" aria-hidden={line.state === "active"}>
                {(((line.ended ?? now) - line.started) / 1000).toFixed(1)} s
              </span>
            </span>
          </li>
        ))}
      </ol>
    </Terminal>
  );
}

const glyphClass: Record<LineState, string> = {
  active: "w-4 shrink-0 text-accent",
  done: "w-4 shrink-0 text-success",
  failed: "w-4 shrink-0 text-danger",
};

function glyph(state: LineState, now: number): string {
  switch (state) {
    case "active":
      return spinner[Math.floor(now / 100) % spinner.length] ?? "·";
    case "done":
      return "✓";
    default:
      return "✗";
  }
}
