# altium-mcp

An [MCP](https://modelcontextprotocol.io) server that lets AI tools read, diff, render **and author** Altium Designer files, so an assistant that
meets a `.SchDoc`, `.PcbDoc`, `.PrjPcb`, `.SchLib`, ... can use a tool instead of staring at a binary file or being pointed at helper projects.

It needs no Altium installation or license. The file decoding comes from
[altium-monkey-fast](https://github.com/bhtdy/altium-monkey-fast) and the diff, BOM and Git / Subversion logic from
[altium-visual-diff](https://github.com/bhtdy/altium-visual-diff). The reading tools never modify anything; the authoring tools (marked below) only
write files and never replace one unless told to.

## Tools: reading and checking

| Tool | What it does |
|---|---|
| `list_changed_files` | Altium files that changed in a Git / Subversion working copy (working tree vs `HEAD`/`BASE`, or between two revisions). Start here to review changes. `summarize` adds object-level change counts per file. |
| `diff_revisions` | Object-level changes of one file between two revisions (components added / removed / moved / re-parametrised, net labels, ports, wires, PCB nets and rules, project documents and parameters, library parts). |
| `diff_files` | The same for two files on disk. |
| `describe_file` | Kind of file and object counts per section. |
| `list_objects` | The objects of one section with their properties (schematic components, PCB components / nets / rules, library parts, project documents and parameters), filterable with `query`. |
| `get_text` | The file as readable text lines (stable dump of documents, text form of libraries, normalized project files). |
| `list_projects` | `.PrjPcb` projects below a folder. |
| `get_bom` | Bill of materials of a project, built from its schematics and `.BomDoc` part choices, optionally grouped (`R3-R5`). |
| `bom_diff` | Bill of materials changes of a project between two revisions (swapped parts, added / removed components). |
| `get_design_rules` | PCB design rules of a project (or one board): kind, enabled, priority, scope expression and parameters with units (clearance, width, vias, ...), filterable by `kind` and `query`. Rule value changes between revisions show up in `diff_revisions` (section `rules`). |
| `check_design_rules` | Have the rules been followed? Reads the board's Altium DRC report (`.DRC`, e.g. in *Project Outputs for ...*): violations per rule with examples, and whether the report is current (not more than 2 minutes older than the board, every entry matching one of the board's rules). Also checks Width, RoutingVias, HoleSize and MinimumAnnularRing directly against the board geometry, honouring rule priority and `InNet` / `InNetClass` / `InDifferentialPair(Class)` scopes. `status` is `violations`, `passed`, `report_stale` or `unverified`. |
| `render_svg` | Renders a schematic or PCB to an SVG file and returns its path. |
| `get_netlist` | The compiled netlist of a project (nets with their `REF.PIN`s, sheets, components with footprint and parameters), computed natively from the schematics. |
| `check_schematic` | ERC-style checks on that netlist: duplicate / unannotated designators, unconnected pins, single-pin nets, split nets (same name on two sheets without a port), several names on one net, output conflicts, missing footprints, symbol pins without pads, missing manufacturer part numbers. Pins under a No ERC marker are accepted. |
| `check_pcb` | Geometric check of a board: copper outside the outline, shorts, clearance, minimum width, unrouted nets (separate copper pieces), and against the schematic: missing / extra components, wrong net on a pad. Outer layers only. |
| `auto_place` / `place_connected` | Propose a placement: pack components into regions, or place each part next to the pads it is connected to (starting from fixed parts, with halos around fine-pitch ICs). |

## Tools: authoring

| Tool | What it writes |
|---|---|
| `create_symbol_library` | A `.SchLib` from specs: IC / connector boxes (pins by side, active-low overbars) and resistor, capacitor, inductor, ferrite, diode, LED, zener, NTC, N / P MOSFET symbols, with hidden sourcing parameters and a footprint link. |
| `create_footprint_library` | A `.PcbLib` from specs in mm: chip (0402..1210 presets), dual (SOIC / SOT-563), quad with exposed pad (QFP / QFN), headers, explicit pads, plus silk, courtyard and a pin 1 mark. |
| `build_schematic_sheet` | A `.SchDoc` from a sheet spec: symbols placed from the SchLib (sheet size chosen to fit), pins joined by net name with wire stubs ending in net labels, power ports (grounds detected) or sheet ports, No ERC marks. |
| `create_project`, `add_to_project` | The `.PrjPcb` and its document list and parameters. |
| `build_pcb` | A `.PcbDoc` from the netlist: outline, every component with its footprint, every pad on its net, silk marks. |
| `set_pcb_rules` | Global clearance, width and via rules of a board. |
| `route_pcb` | Grid autorouter for two layers (45 degree tracks, vias, per-net widths, escape stubs for fine-pitch pads, failure reasons). |
| `stitch_ground_vias`, `pour_copper` | Ground stitching vias and a clearance-aware copper fill on one layer. |
| `build_design` | All of the above from one JSON spec (parts catalog with manufacturer part numbers and supplier links, symbols, footprints, sheets, board); see `designspec.py`. The NanoScaleShield project is a worked example. |

Typical flow: libraries -> sheets -> `check_schematic` -> placement -> `build_pcb` -> `set_pcb_rules` -> `route_pcb` -> ground pour -> `check_pcb`, then
open the result in Altium and run its ERC / DRC. **The checks here are native approximations, not Altium's engine.**

Current limits of the authoring side: the router leaves a few nets unrouted on dense fine-pitch parts (it reports which and why: it does not do
rip-up-and-reroute or controlled fan-out yet); copper pours are static regions computed from the board at that moment; schematics are netlist-style
(labels and ports, no hand-drawn wiring); only two copper layers; generated footprints are nominal land patterns and must be checked against the
manufacturer's drawing before fabrication.

Supported files: `.SchDoc`, `.PcbDoc`, `.SchDot`, `.PcbDot`, `.Sch`, `.Pcb`, `.SchLib`, `.PcbLib`, `.PrjPcb`, `.OutJob`, `.BomDoc`, `.LibPkg`,
`.DsnWrk`, `.PrjScr`, `.PrjPcbStructure` and the other Altium project text files.

Results are paged (`limit` / `offset`; `next_offset` is `null` on the last page). Revisions are whatever `git` or `svn` accept
(`HEAD~2`, a tag, a hash, `BASE`, `120`); an empty revision means the file on disk. Limits of the BOM: no assembly variants, no expansion of
repeated sheets, and no lifecycle, price or stock data.

**Design rule checking.** Altium's DRC engine only runs inside Altium, so this server does not re-implement it. Clearance, short-circuit,
unrouted nets and the other relational rules are known only from Altium's DRC report; if there is none, or it is stale, `check_design_rules`
says `unverified` / `report_stale` instead of passing the board, and the fix is to re-run the DRC in Altium. The native checks cover single-object rules only,
and skip widths on inner layers of rules that carry per-layer limits, because that mapping is not verified.

## Install

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/). Git (and `svn` for Subversion working copies) must be on `PATH`.

```powershell
uv tool install git+https://github.com/bhtdy/altium-mcp
```

Then register it once in your MCP client so it applies to every project.

**VS Code** (`mcp.json`):

```json
{ "servers": { "altium": { "type": "stdio", "command": "altium-mcp" } } }
```

**GitHub Copilot CLI** (`~/.copilot/mcp-config.json`) and **Claude Desktop** (`claude_desktop_config.json`):

```json
{ "mcpServers": { "altium": { "command": "altium-mcp", "args": [] } } }
```

Without installing, `uvx --from git+https://github.com/bhtdy/altium-mcp altium-mcp` works as the command too.

## Develop

```powershell
git clone https://github.com/bhtdy/altium-mcp
cd altium-mcp
.\scripts\setup.ps1
```

`setup.ps1` checks for `git` and `uv` (installing uv with `winget` if missing), checks that the git dependencies are reachable, runs
`uv sync --extra dev`, fetches the sample files next to the repo (`..\altium-monkey-fast`, only `examples/assets`) and runs the tests.
Add `-Register` to also register the checkout in `~/.copilot/mcp-config.json`, or `-SkipTests` to skip the test run.
VS Code picks the server up from `.vscode/mcp.json` when the folder is opened. By hand: `uv sync --extra dev` and `uv run pytest`.

Most tests build throw-away Git repositories. The ones that need real schematics, boards and projects use the sample files of
`altium-monkey-fast` (`..\altium-monkey-fast\examples\assets`, or the folder in `ALTIUM_SAMPLES`) and are skipped when those are missing (they fail instead when the `CI` environment variable is set).

## License

AGPL-3.0-or-later, like the Altium libraries it is built on (see `LICENSE`). If you offer this server over a network, the AGPL applies to it.
