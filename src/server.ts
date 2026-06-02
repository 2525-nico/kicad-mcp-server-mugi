/**
 * Minimal read-only KiCad MCP Server
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { spawn, exec, ChildProcess } from "child_process";
import { existsSync, readdirSync } from "fs";
import { join, dirname } from "path";
import { z } from "zod";

// ------------------------------------------------------------------ //
// Python executable discovery                                          //
// ------------------------------------------------------------------ //

function getWindowsKiCadPythonCandidates(): string[] {
  const roots = [
    process.env.LOCALAPPDATA
      ? join(process.env.LOCALAPPDATA, "Programs", "KiCad")
      : undefined,
    "C:\\Program Files\\KiCad",
    "C:\\Program Files (x86)\\KiCad",
  ].filter((r): r is string => Boolean(r));

  const candidates: string[] = [];
  for (const root of roots) {
    if (!existsSync(root)) continue;
    try {
      const dirs = readdirSync(root, { withFileTypes: true })
        .filter((e) => e.isDirectory())
        .map((e) => e.name)
        .sort((a, b) => b.localeCompare(a, undefined, { numeric: true }));
      for (const d of dirs) {
        candidates.push(join(root, d, "bin", "python.exe"));
      }
    } catch {}
  }
  return [...new Set(candidates)];
}

function findPythonExecutable(scriptDir: string): string {
  // 1. Explicit env override
  if (process.env.KICAD_PYTHON) return process.env.KICAD_PYTHON;

  // 2. Project virtualenv
  const venvCandidates =
    process.platform === "win32"
      ? [join(scriptDir, ".venv", "Scripts", "python.exe")]
      : [
          join(scriptDir, ".venv", "bin", "python"),
          join(scriptDir, "venv", "bin", "python"),
        ];
  for (const c of venvCandidates) {
    if (existsSync(c)) return c;
  }

  // 3. KiCad-bundled Python (Windows)
  if (process.platform === "win32") {
    for (const c of getWindowsKiCadPythonCandidates()) {
      if (existsSync(c)) return c;
    }
  }

  // 4. System Python
  return process.platform === "win32" ? "python" : "python3";
}

// ------------------------------------------------------------------ //
// Server class                                                         //
// ------------------------------------------------------------------ //

export class KiCadMcpServer {
  private server: McpServer;
  private transport: StdioServerTransport;
  private pythonProcess: ChildProcess | null = null;
  private readonly scriptPath: string;
  private readonly pythonExe: string;

  // Response handling
  private buffer = "";
  private pending: {
    resolve: (v: unknown) => void;
    reject: (e: Error) => void;
    timer: ReturnType<typeof setTimeout>;
  } | null = null;
  private queue: Array<{
    command: string;
    params: unknown;
    resolve: (v: unknown) => void;
    reject: (e: Error) => void;
  }> = [];
  private busy = false;

  // Ready handshake
  private readyResolve: (() => void) | null = null;
  private readyPromise: Promise<void>;
  private readySettled = false;

  constructor(scriptPath: string) {
    this.scriptPath = scriptPath;
    this.pythonExe = findPythonExecutable(dirname(scriptPath));
    this.server = new McpServer({ name: "kicad-reader", version: "1.0.0" });
    this.transport = new StdioServerTransport();
    this.readyPromise = new Promise((res) => {
      this.readyResolve = res;
    });
    this.registerTools();
  }

  // ---------------------------------------------------------------- //
  // Tool registration                                                  //
  // ---------------------------------------------------------------- //

  private registerTools(): void {
    const call = (command: string, params: unknown) =>
      this.call(command, params);

    // Path parameter descriptions per tool
    const omitNote =
      "Omit after calling get_project_info once — the path will be remembered for the session.";
    const proOrPcbDesc =
      "Path to a KiCad file (.kicad_pro, .kicad_pcb, or .kicad_sch). " +
      "The server resolves the correct file automatically. " + omitNote;
    const pcbOnlyDesc =
      "Path to the PCB file (.kicad_pcb or .kicad_pro). " +
      "Schematic paths (.kicad_sch) are not supported here. " + omitNote;
    const schOrPcbDesc =
      "Path to the file. Pass .kicad_pcb (or .kicad_pro) for board data, " +
      ".kicad_sch for schematic data. " +
      ".kicad_pro resolves to .kicad_pcb by default — " +
      "pass .kicad_sch explicitly if you want schematic data (value, footprint, datasheet). " +
      omitNote;

    const optPath = (desc: string) => z.string().optional().describe(desc);

    this.server.tool(
      "get_project_info",
      "Get a high-level overview of a KiCad project: name, directory, which files exist, " +
        "and component/net counts from both the schematic and the PCB. " +
        "Call this first — it sets the default path for all subsequent tools.",
      { path: z.string().describe(proOrPcbDesc) },
      async ({ path }) => text(await call("get_project_info", { path })),
    );

    this.server.tool(
      "get_board_summary",
      "Get a summary of the PCB board: physical size (mm), copper layer count, " +
        "number of placed components, net count, and unrouted connections. " +
        "Requires a .kicad_pcb (or .kicad_pro) path.",
      { path: optPath(pcbOnlyDesc) },
      async ({ path }) => text(await call("get_board_summary", { path: path ?? "" })),
    );

    this.server.tool(
      "get_schematic_summary",
      "Get a summary of the schematic: component count and net label names " +
        "(including power symbols such as GND and VCC). " +
        "Requires a .kicad_sch (or .kicad_pro) path.",
      { path: optPath(proOrPcbDesc) },
      async ({ path }) => text(await call("get_schematic_summary", { path: path ?? "" })),
    );

    this.server.tool(
      "list_components",
      "List all components as reference/value pairs (e.g. R1 → 10kΩ). " +
        "Pass .kicad_pcb (or .kicad_pro) for board data, .kicad_sch for schematic data. " +
        ".kicad_pro resolves to .kicad_pcb by default.",
      { path: optPath(schOrPcbDesc) },
      async ({ path }) => text(await call("list_components", { path: path ?? "" })),
    );

    this.server.tool(
      "get_component_info",
      "Get detailed information about one or more components. " +
        "Pass .kicad_pcb (or .kicad_pro) to get pin-to-net connections. " +
        "Each pin entry includes: net name, optional pin function name (e.g. PA0), " +
        "and connected_to (list of other components on the same net). " +
        "For high-fanout nets such as GND or VCC, connected_to is omitted and " +
        "connected_count is shown instead to keep the response compact. " +
        "Pass .kicad_sch to get schematic data only: value, footprint name, and datasheet — " +
        "pin connections are NOT available from the schematic file. " +
        "Use refs=[...] to fetch multiple components in one call.",
      {
        path: optPath(schOrPcbDesc),
        ref: z.string().optional().describe(
          "Single component reference, e.g. 'R1'. Use this or refs, not both.",
        ),
        refs: z.array(z.string()).optional().describe(
          "Multiple component references, e.g. ['U1', 'U2']. Returns an object keyed by ref.",
        ),
        include_unconnected: z.boolean().optional().describe(
          "Set to true to include unconnected- nets in pin_nets. Default: false.",
        ),
      },
      async ({ path, ref, refs, include_unconnected }) =>
        text(await call("get_component_info", {
          path: path ?? "", ref, refs, include_unconnected,
        })),
    );

    this.server.tool(
      "list_net_names",
      "List all electrical net names in the PCB (e.g. GND, VCC, SDA). " +
        "Auto-generated unconnected nets (unconnected-...) are hidden by default; " +
        "pass include_unconnected=true to show them. " +
        "Requires a .kicad_pcb (or .kicad_pro) path.",
      {
        path: optPath(pcbOnlyDesc),
        include_unconnected: z.boolean().optional().describe(
          "Set to true to include auto-named unconnected nets. Default: false.",
        ),
      },
      async ({ path, include_unconnected }) =>
        text(await call("list_net_names", { path: path ?? "", include_unconnected })),
    );

    this.server.tool(
      "get_net_connections",
      "Show every component pin connected to a given net (e.g. all pads on GND). " +
        "PCB data only — requires a .kicad_pcb (or .kicad_pro) path. " +
        "Use list_net_names first to get exact net names.",
      {
        path: optPath(pcbOnlyDesc),
        net_name: z.string().describe(
          "Net name exactly as returned by list_net_names, e.g. 'GND' or '+3.3V'.",
        ),
      },
      async ({ path, net_name }) =>
        text(await call("get_net_connections", { path: path ?? "", net_name })),
    );

    this.server.tool(
      "get_component_connections",
      "Show what each pin of a component connects to across the entire board. " +
        "For every connected pin, returns the net name and all other components/pins on that net. " +
        "Unconnected pins are excluded. Requires a .kicad_pcb (or .kicad_pro) path. " +
        "Use this to trace a signal path: e.g. 'where does U1.PA0 go?'",
      {
        path: optPath(pcbOnlyDesc),
        ref: z.string().describe("Component reference, e.g. 'U1'. Use list_components to find valid refs."),
      },
      async ({ path, ref }) =>
        text(await call("get_component_connections", { path: path ?? "", ref })),
    );

    this.server.tool(
      "get_drc_results",
      "Run the KiCad Design Rule Check (DRC) on the PCB and return violations " +
        "(clearance errors, unconnected pads, silkscreen issues, etc.). " +
        "Each violation includes severity and type. " +
        "When the violation involves a footprint (silkscreen, courtyard, etc.), " +
        "a refs field lists the affected component references (e.g. ['U1', 'R1']). " +
        "Track or via violations have no refs because they are not tied to a specific component — " +
        "this is a KiCad API limitation, not a bug. " +
        "Requires a .kicad_pcb (or .kicad_pro) path. May take up to 2 minutes.",
      { path: optPath(pcbOnlyDesc) },
      async ({ path }) => text(await call("get_drc_results", { path: path ?? "" })),
    );

    this.server.tool(
      "get_erc_results",
      "Run the KiCad Electrical Rules Check (ERC) on the schematic and return violations " +
        "(unconnected pins, missing power flags, conflicting drivers, etc.). " +
        "Requires a .kicad_sch (or .kicad_pro) path. May take up to 2 minutes.",
      { path: optPath(proOrPcbDesc) },
      async ({ path }) => text(await call("get_erc_results", { path: path ?? "" })),
    );
  }

  // ---------------------------------------------------------------- //
  // Lifecycle                                                          //
  // ---------------------------------------------------------------- //

  async start(): Promise<void> {
    await this.spawnPython();
    await this.waitReady(30_000);
    await this.server.connect(this.transport);
    process.stderr.write("KiCad MCP server ready\n");
  }

  async stop(): Promise<void> {
    this.pythonProcess?.kill();
    this.pythonProcess = null;
  }

  // ---------------------------------------------------------------- //
  // Python process management                                          //
  // ---------------------------------------------------------------- //

  private async spawnPython(): Promise<void> {
    const env: NodeJS.ProcessEnv = { ...process.env };

    // On Windows, ensure KiCad's lib path is in PYTHONPATH so pcbnew is importable.
    if (process.platform === "win32") {
      const pyExeDir = dirname(this.pythonExe);
      const libPath = join(pyExeDir, "..", "lib", "python3", "dist-packages");
      const existing = env.PYTHONPATH || "";
      env.PYTHONPATH = existing ? `${libPath};${existing}` : libPath;
    }

    const proc = spawn(this.pythonExe, [this.scriptPath], {
      stdio: ["pipe", "pipe", "inherit"],
      env,
    });

    proc.on("error", (err) => {
      process.stderr.write(`Python process error: ${err.message}\n`);
    });
    proc.on("exit", (code) => {
      process.stderr.write(`Python process exited with code ${code}\n`);
      this.pythonProcess = null;
    });

    proc.stdout!.on("data", (chunk: Buffer) => this.onData(chunk));

    this.pythonProcess = proc;
  }

  private onData(chunk: Buffer): void {
    this.buffer += chunk.toString();

    // Process all complete lines
    let nl: number;
    while ((nl = this.buffer.indexOf("\n")) !== -1) {
      const line = this.buffer.slice(0, nl).trim();
      this.buffer = this.buffer.slice(nl + 1);
      if (!line) continue;

      let parsed: unknown;
      try {
        parsed = JSON.parse(line);
      } catch {
        process.stderr.write(`Non-JSON from Python: ${line}\n`);
        continue;
      }

      // Ready signal
      if (
        !this.readySettled &&
        typeof parsed === "object" &&
        parsed !== null &&
        (parsed as Record<string, unknown>).type === "ready"
      ) {
        this.readySettled = true;
        this.readyResolve?.();
        continue;
      }

      // Tool response
      if (this.pending) {
        const { resolve, timer } = this.pending;
        clearTimeout(timer);
        this.pending = null;
        resolve(parsed);
        this.busy = false;
        this.drainQueue();
      }
    }
  }

  private waitReady(timeoutMs: number): Promise<void> {
    return Promise.race([
      this.readyPromise,
      new Promise<void>((_, reject) =>
        setTimeout(
          () => reject(new Error(`Python did not send ready within ${timeoutMs}ms`)),
          timeoutMs,
        ),
      ),
    ]);
  }

  // ---------------------------------------------------------------- //
  // Request queue                                                      //
  // ---------------------------------------------------------------- //

  private call(command: string, params: unknown): Promise<unknown> {
    return new Promise((resolve, reject) => {
      this.queue.push({ command, params, resolve, reject });
      if (!this.busy) this.drainQueue();
    });
  }

  private drainQueue(): void {
    if (this.busy || this.queue.length === 0) return;
    const item = this.queue.shift()!;
    this.busy = true;
    this.sendRequest(item.command, item.params, item.resolve, item.reject);
  }

  private sendRequest(
    command: string,
    params: unknown,
    resolve: (v: unknown) => void,
    reject: (e: Error) => void,
  ): void {
    if (!this.pythonProcess?.stdin) {
      reject(new Error("Python process not running"));
      this.busy = false;
      this.drainQueue();
      return;
    }

    const timeout = ["get_drc_results", "get_erc_results"].includes(command)
      ? 130_000
      : 30_000;

    const timer = setTimeout(() => {
      this.pending = null;
      this.busy = false;
      reject(new Error(`Command '${command}' timed out after ${timeout}ms`));
      this.drainQueue();
    }, timeout);

    this.pending = { resolve, reject, timer };
    this.pythonProcess.stdin.write(
      JSON.stringify({ command, params }) + "\n",
    );
  }
}

// ------------------------------------------------------------------ //
// Helpers                                                              //
// ------------------------------------------------------------------ //

function text(data: unknown) {
  return {
    content: [
      {
        type: "text" as const,
        text: typeof data === "string" ? data : JSON.stringify(data, null, 2),
      },
    ],
  };
}
