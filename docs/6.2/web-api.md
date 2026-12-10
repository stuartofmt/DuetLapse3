# duetLapse3 web API

The duetLapse3 page uses these URLs, and you can call them yourself, for example from a script. They are on the page's address, `http://<this computer>:<port>`, which is shown in the log (`duetLapse3 page: http://…`). A list of the routes is also at `http://<this computer>:<port>/docs`.

## Actions

All of these use GET.

| URL | What it does |
| --- | --- |
| `/command/<command>` | `start`, `stop`, `pause`, `continue`, `printcomplete` or `terminate` (see [gcode](gcode.md)). Ignored and logged if it isn't allowed in the current state. `terminate` is allowed in any state |
| `/change?<setting>=<value>` | Change settings in memory, used straight away and not saved. Give one or more, e.g. `/change?park=True&park_xy=10,200`: all of them are used or none, with a 400 reply listing the errors and an alert on the page. The settings are listed in [gcode](gcode.md#changing-a-setting) |
| `/snapshot` | Make a video of the images so far (`?camera=1` or `?camera=2` for one camera) |
| `/makevideo?path=<folder>&xtratime=false` | Make a video from an image folder |
| `/videosettings?fps=<n>&minvideo=<n>&maxvideo=<n>` | Change the video settings (give any of them): `minvideo` sets `min_video_seconds`, `maxvideo` sets `video_length`. The parameter names are kept from earlier versions |
| `/getfile?path=<file>` | Download a file in the image folder, or the log file |
| `/zip?path=<folder>` | Zip an image folder |
| `/delete?path=<file or folder>` | Delete a file or folder in the image folder |
| `/camera/preview?url=<camera url>` | One image from a camera URL |
| `/camera/snapshot?camera=<1 or 2>` | One image now from that camera, if it's in use (404 if not). The Status tab shows it until the first image is captured |

## Limits

duetLapse3 has no login, so the API protects itself in two ways:

- **Only the image folder.** `/getfile`, `/api/files`, `/delete`, `/zip` and `/makevideo` only accept paths inside the image folder (`<image_dir>/<computer>/<printer>`); `/getfile` also serves the log files. Anything else gets a 403. The image folder itself can't be deleted, zipped or made into a video, and the current print's folder can't be deleted or zipped (409).
- **Not from other web sites.** A request that a browser says came from another site (or from another port on the same computer, such as DWC's own page) gets a 403, so a web page can't make your browser start, stop, delete or zip. The page itself loads anywhere, including in DWC. Scripts, `curl` and gcode commands (`M3291`) aren't affected; neither is typing an action URL into the browser's address bar.
- **Only DWC can frame the page.** The page (and `/docs`) can only be shown inside DWC (on this computer or the printer, by its address or name) - not inside another site's page, which could trick clicks on it. If DWC is opened by a name duetLapse3 doesn't know (e.g. your own DNS name), open the page directly at its own address.
- **Passwords stay on the computer.** The printer password, and the password in a camera URL with a login (`http://user:password@...`), are sent to the page as `••••••••`; saving that keeps the saved password. A kept password is only used for the address it was saved for: a camera password only for the same camera (scheme, user, host and port), and the printer password only while the printer's host is unchanged. Change the printer's address and its password must be entered again (400), unless it is the default or blank.

## Data

The page reads its data as JSON:

| URL | What it returns |
| --- | --- |
| `/api/status` | What duetLapse3 and the printer are doing, images captured, layer, last image, and `settingsAlert`: why settings were not applied, if they weren't |
| `/api/events` | The same status as Server-Sent Events, sent whenever it changes, plus `files` and `settings` events when files are deleted or zipped and when the settings are saved, and `log` events when the log file grows or a new one starts |
| `/api/files?path=<folder>` | The files in a folder (blank = the top folder) |
| `/api/log?offset=<n>&number=<n>` | The log file from byte `offset`, in whole lines, with the `offset` and log `number` to ask for next. With no offset, or if a new log has started since `number`: the last 256 KB. `previous` is the path of the previous log |
| `/api/settings?tab=<tab>` | The settings shown on a tab (`config` is General on the Config tab, and `capture`, `execution` and `files` are its other tabs, or `video`), with their values. The printer password is never sent: when one is set, `••••••••` is sent instead, and saving that keeps the password |
| `/api/cameras` | Each camera's URL (with any login password as `••••••••`) and whether it is on |

## Saving settings

These take a POST with the settings as JSON, e.g. `{"capture_seconds": 30}`. Every value is checked first, and nothing is saved if any are wrong or if settings conflict: the reply then lists the errors, one per setting (a conflict is listed under `""`).

| URL | Settings |
| --- | --- |
| `/config/save` | Any of the settings on the Config tabs (General, Image Capture, Execution and File Settings). Saved, and used straight away - apart from the printer settings while the printer is connected and `image_dir` while a print's images are being saved, which wait until the print completes (or `/command/printcomplete`), and `allow_multiple_instances` and `open_browser`, used the next time duetLapse3 starts. A new `UI_port` moves the page there; the reply's `moveTo` is the new port |
| `/video/save` | The video settings, used straight away |
| `/cameras/save` | `camera1_url` and `camera2_url`, used straight away |
| `/cameras/enable` | `{"key": "camera1_on", "enabled": false}` - switch a camera on or off |
| `/settings/alert/clear` | No settings: closes the alert given by `settingsAlert` in `/api/status` |
| `/printer/connect` | `duet_ip`, `duet_port` and `duet_password`, while the printer is not connected - saved, then duetLapse3 tries to connect at once |

## Earlier versions

Action URLs from earlier versions, such as `http://<this computer>:<port>/?command=start`, still work. The old `?displayStatus` style calls, which returned parts of the old page, have been removed; use `/api/status` and the other JSON URLs instead.

The page itself is built from `ui/` (see [ui/README.md](https://github.com/stuartofmt/DuetLapse3/blob/3.7.1/ui/README.md)).
