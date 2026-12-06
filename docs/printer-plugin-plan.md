# PrintWarden printer plugin: plan

Status: draft, 2026-12-06. Nothing built yet.

A small plugin that runs on each printer next to the PrintWarden server. The
server keeps doing the heavy work: camera frames, models, timelapse renders,
notifications. The plugin covers what the server cannot do from outside the
printer:

- run code at a fixed point in a print, before the printer moves;
- hold a print until the server has answered;
- see the G-code file and the printer's own config.

## Name and layout

- Repo: `DIEHARDave/printwarden-klipper`. One repo for every firmware, like
  `lanetag-klipper`.
- On the printer: plugin name `printwarden`, Klipper section `[printwarden]`,
  module `printwarden.py`, macros in `printwarden.cfg`.
- One Klipper extras file, standard library only (`json`, `urllib`,
  `threading`). It needs no pip packages, because the U1, Kiln and Zmod
  can't install them easily.
- Per-firmware folders hold only the install, update and uninstall scripts:
  `zmod/`, `kiln/` (`root/` only if ever needed), `flsun/`, `snapmaker_u1/`,
  `klipper/` (generic: Sovol, Voron and the like). OpenCreator uses
  `opencreator-plugin.json`.

## How the plugin and the server talk

The hard part. During a print start, Klipper is inside one G-code command
(the start macro, or `SDCARD_PRINT_FILE`). Every G-code the server sends
through Moonraker waits until that command ends. That includes
`/printer/print/pause`. So the server cannot answer the plugin with G-code
while the plugin is holding the print.

**Plugin to server over HTTP (the main path).** The plugin calls the server
directly, for example `POST http://<server>:8095/api/plugin/gate`. It uses a
worker thread and waits with `reactor.pause()`, the way `G4` waits. Klipper
stays responsive, and nothing goes through the G-code queue.

**Pairing.** The plugin needs the server's URL. Either:
- the server writes it while the printer is idle: `PRINTWARDEN_PAIR
  SERVER=http://10.0.1.206:8095 NAME=AD5X-1`, stored in the plugin's own
  JSON file in `printer_data/config`; or
- the user sets `server:` in `[printwarden]`.

Pairing also stores the printer name the server uses, so the server knows
which printer is calling.

**Server to plugin when idle.** G-code macros through Moonraker, as now.

**Status for everyone.** The plugin's `get_status()` publishes an object,
`printer.printwarden`: version, paired yes/no, gate state, last bed-check
result, timelapse check result. Fluidd, Mainsail, HelixScreen and the server
(websocket subscription) all see it with no extra API.

To check: can Moonraker pass a custom Klipper webhooks endpoint
(`printwarden/answer`) on to the server? If it can, the server could answer
on that endpoint instead of the plugin waiting on HTTP. It isn't needed for
the first version.

## Feature 1: bed check at print start

### Where it hooks in

At `klippy:ready`, the plugin wraps the existing `SDCARD_PRINT_FILE` handler,
whatever registered it: Klipper itself, or a firmware macro that renamed it.
The wrapper runs the gate, then calls the original.

- Every print Moonraker starts goes through `SDCARD_PRINT_FILE`: Fluidd,
  Mainsail, HelixScreen, Orca upload-and-print. So one hook works on every
  firmware, and no user has to edit `PRINT_START`.
- It runs before heating and before any movement. If the plugin refuses,
  the print never starts. That's cleaner than pausing a print that has
  already begun.
- Optional second hook: `start_macro:` (for example `PRINT_START`), for
  printers whose own screen starts prints another way.

To check per firmware: does the stock screen start prints through
`SDCARD_PRINT_FILE`? This matters for the AD5X and C5 stock screens on Zmod,
and the U1 Snapmaker screen on PAXX.

### The gate

Decided 2026-12-06: a bed that may not be clear **pauses the print at its
start**. It doesn't refuse the print. The person checks the bed, through the
camera or at the printer, then resumes or cancels.

1. The plugin sets `gate: checking` and calls the server's
   `/api/plugin/gate` with the file name. It waits a few seconds, inside
   the wrapper, before the file starts.
2. The server takes a frame and compares it with the printer's empty-bed
   reference. It answers `clear`, `not_clear` (with a reason and a frame ID)
   or `unsure`.
3. The plugin acts on the answer:
   - `clear`: the print starts as normal.
   - `not_clear`: the print starts and is paused at once, before its first
     line runs. Nothing is heated and nothing has moved. `gate: paused`.
   - `unsure`: treated like `not_clear` only when the bed check is set
     to `block`. Otherwise the print starts.
   - Server unreachable, or no answer within 20 s: follow the
     `printwarden_unreachable` setting (below). The default is `continue`:
     the console says `PrintWarden could not be reached (<reason>): bed not
     checked, the print continues.` and the print starts.

4. The message (where the person will look):
   - Mainsail, Fluidd and HelixScreen: a Klipper `action:prompt` dialog,
     "PrintWarden: the bed may not be clear. Check it, then Resume or
     Cancel", with Resume and Cancel buttons.
   - U1: also the printer's own exception dialog (`exception_manager`, the
     same way `defect_detection` reports). The Snapmaker screen shows it.
   - Console: `RESPOND` plus `M117`. `print_stats.message`, if the
     firmware shows it.
   - Remote: a PrintWarden notification with the frame and a link. A card
     on the page with the frame, the live camera, and **Bed is clear,
     resume** and **Cancel print** buttons. Moonraker's resume and cancel
     work here, because the printer is paused and free.
5. Resume: the printer's screen, Mainsail/Fluidd, HelixScreen or the
   PrintWarden page.

### Setting: what to do when PrintWarden can't be reached

Decided 2026-12-06: continue by default, with a console warning. A user who
wants a print never to run unchecked can change it.

- `continue` (default): console warning, the print runs.
- `pause`: the same start pause as a bed that may not be clear. The message
  is "PrintWarden could not be reached: check the bed, then Resume or
  Cancel".

Where the setting lives, read in this order:

1. `variables.cfg` (Klipper `[save_variables]`): variable
   `printwarden_unreachable`. Set it with
   `SAVE_VARIABLE VARIABLE=printwarden_unreachable VALUE='"pause"'`, or
   with the plugin's command `PRINTWARDEN_SET UNREACHABLE=pause`.
2. `[printwarden]` option `unreachable: pause` in the user's own config.
   This is for printers without `[save_variables]`.
3. Default `continue`.

`PRINTWARDEN_SET` writes to `variables.cfg` when the printer has
`[save_variables]`. Otherwise it writes to the plugin's own JSON file
(pairing file), which counts as step 1. `PRINTWARDEN_STATUS` prints the
value in use and where it came from.

Checked 2026-12-06:

| Printer | `[save_variables]` file |
|---|---|
| AD5X-2 (Kiln) | `/home/klipper/printer_data/config/variables.cfg` |
| C5 (Zmod) | `/usr/data/config/mod_data/variables.cfg` (AD5X-1 on Zmod: likely the same, check) |
| T1 | `~/savedVariables1.cfg` = `/home/pi/savedVariables1.cfg` (Klipper runs as `pi`) |
| U1 (PAXX) | none: uses the plugin's JSON file or `[printwarden]` |

Values are words (`'continue'`, `'pause'`), not numbers (decided
2026-12-06). The file then explains itself, and a new mode is a new word
with no number to look up. Users set it with `PRINTWARDEN_SET`, which
writes the quotes, so nobody has to type `VALUE='"pause"'`.

The plugin never adds a `[save_variables]` section. Klipper allows only
one, and a firmware that adds one later would then fail to start.
### Built 2026-12-06: hold before the start, not a pause after it

Zmod's `SDCARD_PRINT_FILE` macro homes (`_G28`) and lifts Z to 50 before the
file starts. The AD5X homes Z on the bed, so "start, then pause" would still
drive into an object on the bed. So the plugin **holds** the
`SDCARD_PRINT_FILE` line instead: nothing runs at all until someone starts it
(`PRINTWARDEN_BED_OK`, `RESUME`, the dialog, or the PrintWarden page) or
drops it (`PRINTWARDEN_CANCEL`). The section below was the first idea and is
kept for the record. The user's intent is the same: check the bed through
the camera or at the printer, then go on or cancel.

### The pause and resume have to be the plugin's own (first idea, superseded)

The usual `PAUSE` and `RESUME` macros (Mainsail/Fluidd client macros, Zmod,
Kiln) park the head, retract, unretract and restore the position. At a cold,
unhomed start they fail: `Extrude below minimum temp`, `Must home axis
first`. So:

- **Pause:** the plugin calls Klipper's core pause directly (`pause_resume`
  pause command and `virtual_sdcard` pause, plus the saved state), without
  the firmware's `PAUSE` macro. Nothing moves.
- **Resume:** the plugin wraps whatever `RESUME` is registered. While
  `gate: paused`, `RESUME` does a light resume: clear the pause and restart
  the file, with no move and no extrusion. Then it calls the cancel/resume
  hooks the firmware's screen expects. Any other time it calls the original
  `RESUME`.
- **Cancel:** the normal `CANCEL_PRINT` is fine: nothing is hot.
- `PRINTWARDEN_BED_OK` is the same as Resume while gate-paused. Outside a
  pause it skips the check for the next print.
- A resume is also training data. "Bed is clear, resume" after a
  `not_clear` is a false alarm, so that frame goes to AI Training marked
  "fine". A cancel marks it "problem".

### Judging an empty bed (server side)

- A reference frame for each printer, from the page: "Bed is clear, save as
  reference".
- The bed area is drawn once as a mask on the page. Only that area is
  compared, so the head, the purge bin or a cable in view doesn't count.
- Compare with the scene-change code the detached-part check already uses
  (`motion.py`), tuned for one frame against the reference.
- The head is wherever the last print left it, which can hide part of the
  bed. If a large part of the mask is hidden, answer `unsure`, not `clear`.
- Refresh the reference over time from checks that passed. Light changes
  through the day.
- U1: the printer has its own `clean_bed` check (`defect_detection`, which
  is on). A per-printer setting chooses "use the printer's own check" or
  PrintWarden's.

Server settings per printer: Bed check `off | alert | block`.

## Feature 2: timelapse settings match the server

The server already reads and writes moonraker-timelapse settings through
`/machine/timelapse/settings` (`autorender` off today). Those settings need
no plugin. The plugin adds the checks that need the printer or the file:

- At print start (same hook): check that the G-code file has a frame
  command (`TIMELAPSE_TAKE_FRAME`, or the firmware's own) in its layer-change
  code. Read only the start of the file plus a sample. If the server wants a
  timelapse and the file has none, warn before the print runs: "no timelapse
  for this print: the slicer profile has no layer-change frame command".
- Check that the timelapse macros are loaded (`[timelapse]` include, macro
  present) and that the camera in the timelapse settings is one Moonraker
  lists.
- Report everything in `printer.printwarden.timelapse` (ok, or a list of
  problems). The server shows it on the printer's tile and can fix the
  Moonraker-side settings itself.
- The server becomes the one place for timelapse choices for each printer:
  enabled, mode (layer or hyperlapse), park head or not, frame rate, Save
  Frames. On pairing and at every print start, the server compares the
  printer's settings with its own and either fixes them or reports them:
  `timelapse_policy: enforce | report`.

To check per firmware:

| Firmware | Timelapse on the printer | Notes |
|---|---|---|
| Zmod (AD5X-1, C5) | moonraker-timelapse | Save Frames off (blocks Moonraker for up to 60 s) |
| Kiln (AD5X-2) | moonraker-timelapse | check it is still the same after Kiln v1 |
| T1 (deltakit) | check | |
| U1 (PAXX) | renders on the printer, server in `sync` mode | the plugin only reports; settings are Snapmaker's |

## Later features (same plugin, same channel)

- U1: pass on the printer's AI report (exception 532) at once, instead of
  waiting for the next poll.
- Layer-change hook: tell the server "a layer just finished, head parked".
  Then the AI checks run on frames with the head out of the way.
- Printer-screen actions: `PRINTWARDEN_IGNORE` ("not a failure") and
  `PRINTWARDEN_STATUS` (failure score shown on HelixScreen or the console).
- The detection score in `printer.printwarden` for HelixScreen and LaneTag
  for HelixScreen cards.
- A clear message on the printer screen when PrintWarden pauses a print
  (`RESPOND`/`M117`), so the person at the printer knows why.

## What each firmware needs

| Firmware | Install | Updates | Notes |
|---|---|---|---|
| Zmod (AD5X-1, C5) | `plugin.json`, `ENABLE_PLUGIN name=printwarden`; `install.sh` links the module into extras | `update_manager` entry in `mod_data/user.moonraker.conf` | |
| Kiln OS v1 | plugin API 1.6, `/data/ad5x/plugins/printwarden`, `ENABLE_PLUGIN NAME=printwarden` | Kiln catalog / Fluidd Software Updates | no `managed_services`; no `kiln_`/`ad5x_` names; needs the Python klippy (the Rust kiln-host doesn't load extras) |
| T1 (deltakit) | entry in deltakit-updater's plugin list, `flsun/install.sh` | deltakit-updater | helix-plugin-manager can switch it on and off |
| Snapmaker U1 (PAXX) | `snapmaker_u1/install.sh`, extended `klipper/` include | `snapmaker_u1/update.sh` (no `update_manager`) | root overlay is wiped at boot unless `/oem/.debug` exists; a firmware update removes it |
| OpenCreator | `oc-plugin install <repo>` | oc-plugin | |
| Generic Klipper | `klipper/install.sh` | `update_manager` | |

Abilities every firmware must give the plugin. Each is present on all of
the above, to confirm on the U1 and the T1:

1. Load a custom Klipper extras module (Python 3).
2. Outbound HTTP from the printer to the server on the LAN.
3. Write a small file in `printer_data/config` (pairing, settings).
4. Read the G-code file being started (virtual_sdcard path).

No root part, udev rule or Moonraker component is needed for these
features.

## Server changes

- `POST /api/plugin/gate` and `/api/plugin/hello` (version, firmware,
  capabilities).
- Pairing: on connect, the server sees `printer.printwarden` and pairs if
  it isn't paired yet. The printer tile shows "plugin vX.Y.Z" or "no
  plugin: bed check and timelapse checks off".
- Per printer: Bed check (`off | alert | block`), bed mask and reference
  frames, `on_unknown`, timelapse policy.
- Gate frames go to the AI Training page too, labelled "bed check". A
  "not clear" that was wrong is training data for a future "object on bed"
  class.

## Order of work

1. Plugin skeleton: `[printwarden]`, status object, pairing, generic
   Klipper install. Test on the Zmod emulator, then AD5X-1.
2. Server `/api/plugin/hello`, plugin version on the tile.
3. `SDCARD_PRINT_FILE` and `RESUME` wraps plus the gate, with a stub server
   answer (always `clear`, then always `not_clear`). Check the start pause,
   the message on each screen, resume from the screen, Mainsail and the
   page, and cancel. Test on the Zmod emulator first, then on AD5X-1 with
   nothing on the bed.
4. Server bed check: reference, mask, compare, `unsure`. Tune with the
   cameras on all five printers.
5. Timelapse checks.
6. Kiln, T1 and U1 packaging. U1 last (overlay, no update_manager).

## Open questions

- ~~Refuse or pause?~~ Decided 2026-12-06: pause at the start, resume from
  the camera or the printer.
- ~~Default when PrintWarden can't be reached?~~ Decided 2026-12-06:
  continue with a console warning; `printwarden_unreachable: pause` in
  `variables.cfg` to stop instead.
- Pausing in the same command as `SDCARD_PRINT_FILE`, before the first line
  runs: test that `virtual_sdcard` stops cleanly with no deadlock on stock
  Klipper, Zmod, Kiln, and the U1's modified `virtual_sdcard`.
- Does each stock screen resume through the `RESUME` command, so the
  wrapper catches it? The AD5X/C5 Zmod screen and the U1 Snapmaker screen
  may use their own path.
- Does a firmware's `idle_timeout` cancel a paused print, or only turn
  off the heaters? A long wait before someone checks the bed must not cancel
  the print.
- Does each stock screen start prints through `SDCARD_PRINT_FILE`?
- Should the U1 use the printer's own `clean_bed` check only, or both?
- Do Zmod or Kiln wrap `SDCARD_PRINT_FILE` already (Zmod preprocess, AFC,
  Kiln IFS mapping)? The wrapper must run outside them and keep their
  behavior.
