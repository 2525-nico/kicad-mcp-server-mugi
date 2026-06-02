/**
 * KiCad MCP Server – entry point
 */

import { join, dirname } from "path";
import { fileURLToPath } from "url";
import { KiCadMcpServer } from "./server.js";

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

async function main() {
  const scriptPath = join(dirname(__dirname), "python", "kicad_reader.py");
  const server = new KiCadMcpServer(scriptPath);

  process.on("SIGINT", () => server.stop().then(() => process.exit(0)));
  process.on("SIGTERM", () => server.stop().then(() => process.exit(0)));

  await server.start();
}

main().catch((err) => {
  process.stderr.write(`Fatal: ${err}\n`);
  process.exit(1);
});
