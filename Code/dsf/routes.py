"""
FastAPI routes for the duetLapse3 web page

The page is built from ui/ (Vue 3 + Vuetify 4, built with Vite) into static/app - see ui/README.md.
It reads its data from the /api/... routes (JSON) and uses the action routes (/command/..., /snapshot, ...).
The older API, http://<ip>:<port>/?<api>=<value> (e.g. ?command=start), still works for the actions - see legacy_api.
"""
import asyncio
import functools
import json
import os
import re
import socket
import threading
import urllib.parse

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse

import camera
import duet_printer  # Communication with the printer
from messages import Message, coded
import state  # Shared state - always use state.<name>
from logger_module import logger

# The duetLapse3 main module, set by duetLapse3.startHttpListener before the server starts.
# duetLapse3 runs as __main__, so importing it here would load a second copy.
dl3 = None


###########################
# Requests from other web sites
# There is no login, so a page on another site could otherwise make the browser of someone using duetLapse3 call it -
# e.g. <img src="http://<ip>:<port>/command/terminate">.  Browsers say where a request comes from (Sec-Fetch-Site, or
# Origin / Referer in older ones): one from another site is refused.  Scripts, curl and gcode commands (M3291) send
# none of these, and the address typed in the browser is Sec-Fetch-Site none - they are allowed
###########################

def from_other_site(request):
    site = request.headers.get('sec-fetch-site')
    if site is not None:
        return site not in ['same-origin', 'none']
    source = request.headers.get('origin') or request.headers.get('referer')
    if not source or source == 'null':
        return source == 'null'  # null: a sandboxed or privacy-restricted page
    hosts = [request.headers.get(h, '').lower() for h in ['host', 'x-forwarded-host']]  # x-forwarded-host: behind a proxy
    return urllib.parse.urlsplit(source).netloc.lower() not in hosts


def same_site_only(request: Request):
    if request.url.path in ['/', '/index'] and not any(api in legacyApis for api in request.query_params):
        return  # The page itself - e.g. in DWC's iframe
    if from_other_site(request):
        logger.info('Refused ' + request.url.path + ' - the request came from another web site')
        raise HTTPException(status_code=403, detail='Requests from other web sites are not allowed')


router = APIRouter(dependencies=[Depends(same_site_only)])

# The built page (see ui/README.md)
appDir = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'static', 'app')


###########################
# Data for the page
###########################

LOG_TAIL = 256 * 1024  # The most of the logfile sent to the page at once (bytes)


def status_data():
    videoMessage = dl3.getVideoMsg()
    return {
        'version': dl3.duetLapse3Version,
        'printerVersion': state.printerVersion,
        'printer': duet_printer.printerAddress(),
        'connected': bool(state.connectionState),
        'connectError': state.connectError,  # Why the printer can not be connected (e.g. wrong password) - '' if not known
        'connectErrorCode': coded(state.connectError),  # Codes (here and below) let the page show the message in its language
        'settingsAlert': state.settingsAlert,  # Why settings were not applied - '' if there is nothing to say
        'settingsAlertCode': coded(state.settingsAlert),
        'duet': state.duet,  # The printer settings - changed on the page when the printer can not be connected
        'duetport': state.duet_port,  # (status field names are unchanged)
        'pid': state.pid,
        'printState': state.printState,
        'action': state.action,
        'duetStatus': state.duetStatus,
        'frames': state.frame1,
        'frames2': state.frame2,
        'imagesNeeded': dl3.imagesForVideo(),  # The fewest images (per camera) that make a video
        'layer': None if state.zo1 is None or state.zo1 < 0 else state.zo1,
        'lastImage': state.lastImage,
        'camera1': dl3.cameraUrl(1) != '',  # In use - has a url and is switched on
        'camera2': dl3.cameraUrl(2) != '',
        'videoMessage': videoMessage,
        'videoMessageCode': coded(videoMessage),
        'imagesAvailable': state.workingDirStatus != -1,
        'allowed': dl3.allowedNextAction(state.action),  # The commands that can be used now
        'canTerminate': not state.plugin,  # As a plugin, DWC starts and stops it
        'onPrintComplete': state.on_print_complete,
        'run': str(state.pid),  # Video result numbers start again when duetLapse3 restarts
        'videoEvents': state.videoEvents,  # The last 10 videos made (or not)
    }


###########################
# Files the page can use - only those in the image folder (topDir), and the logfiles
###########################

def inside(path, folder):
    # True if path is folder or is in it (links followed)
    try:
        real, top = os.path.realpath(path), os.path.realpath(folder)
        return os.path.commonpath([real, top]) == top
    except (TypeError, ValueError):  # e.g. not text, or on another drive (Windows)
        return False


def in_image_folder(path, top_allowed=True):
    # top_allowed False: the image folder itself is refused (it can't be deleted, zipped or made into a video)
    if not isinstance(path, str) or path == '' or not inside(path, state.topDir):
        return False
    return top_allowed or os.path.realpath(path) != os.path.realpath(state.topDir)


def log_files():
    return [] if state.no_log else [state.logfilename, os.path.join(state.configdir, dl3.previousLogFileName)]


def readable(path):
    return in_image_folder(path) or (isinstance(path, str) and path != '' and
                                     os.path.realpath(path) in [os.path.realpath(f) for f in log_files()])


def refused(path):
    logger.info('Refused ' + str(path) + ' - only files in the image folder ' + str(state.topDir) + ' can be used')
    return PlainTextResponse('Only files in the image folder can be used', status_code=403)


def current_dir_pid():
    return str(state.pid) + '_' + str(state.pidIncrement)  # The current job's folder starts with this


def in_use(path):
    logger.info('Refused ' + str(path) + ' - it is the current print job\'s')
    return PlainTextResponse('The current print job\'s files can not be changed', status_code=409)


def delete_path(path):
    if not in_image_folder(path, top_allowed=False):
        return refused(path)
    if current_job(path, current_dir_pid()):
        return in_use(path)
    dl3.deleteFileFolder(path)
    return None


def zip_path(path):
    if not in_image_folder(path, top_allowed=False):
        return refused(path)
    if current_job(path, current_dir_pid()):
        return in_use(path)
    dl3.makeArchive(path)
    return None


def files_data(path):
    # The files and folders in path ('' = the top folder), and what can be done with each
    if path == '':
        path = state.topDir
    if not os.path.isdir(path):
        return None
    try:
        names = os.listdir(path)
    except OSError as e:
        logger.info('No files found: ' + str(e))
        names = []

    jpegfiles = ['.jpeg', '.jpg']
    deletablefiles = ['.mp4', '.zip', '.log']
    kinds = {'.jpeg': 'image', '.jpg': 'image', '.png': 'image', '.mp4': 'video', '.zip': 'zip', '.log': 'log'}
    dirPid = current_dir_pid()  # The current job - its folder (and anything in it) is not deletable

    entries = []
    for name in names:
        if name.startswith('.'):  # Hidden - e.g. a video being made
            continue
        full = os.path.join(path, name)
        try:
            info = os.stat(full)
        except OSError:
            continue
        isDir = os.path.isdir(full)
        ext = os.path.splitext(name)[1].lower()
        deletable = False
        imageFiles = []
        if isDir:
            imageFiles = folder_images(full, jpegfiles)
            deletable = not current_job(full, dirPid)
        elif ext in deletablefiles and name != 'startup.log' and not current_job(full, dirPid):
            deletable = True
        images = len(imageFiles) > 0
        entries.append({'name': name, 'path': full, 'isDir': isDir, 'kind': 'folder' if isDir else kinds.get(ext, 'file'),
                        'size': None if isDir else info.st_size, 'modified': info.st_mtime,
                        'images': len(imageFiles) if isDir else None,
                        'videos': folder_videos(full) if isDir else None,
                        'thumbnail': thumbnail(imageFiles) if images else (full if kinds.get(ext) == 'image' else None),
                        'canDelete': deletable, 'canZip': deletable and images, 'canVideo': deletable and images})
    entries.sort(key=lambda e: -e['modified'])  # Newest first

    isTop = os.path.realpath(path) == os.path.realpath(state.topDir)
    return {'path': path, 'top': state.topDir, 'parent': None if isTop else os.path.dirname(path), 'entries': entries}


def current_job(path, dirPid):
    # True if path is the current job's folder (<pid>_<n>, or <pid>_<n>_<jobname> once renamed) or is in it
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(state.topDir))
    first = rel.split(os.sep)[0]
    return first == dirPid or first.startswith(dirPid + '_')


def log_size():
    try:
        return 0 if state.no_log else os.path.getsize(state.logfilename)
    except OSError:
        return 0


def log_data(offset, number=0, showPrevious=False):
    # The logfile from offset (bytes) - whole lines only.  offset < 0, or one that can't be carried on from
    # (another logfile than number, if given, or too much is new), gives the end of the logfile instead: reset is then true
    # showPrevious: the logfile from the run before this one instead of the current one.  previous: that file, if there is one
    if state.no_log:
        return {'enabled': False}
    previous = os.path.join(state.configdir, dl3.previousLogFileName)
    previous = previous if os.path.isfile(previous) else ''
    logfile = previous if showPrevious else state.logfilename
    if not logfile:
        return {'enabled': True, 'file': '', 'previous': '', 'error': 'There is no previous logfile'}
    try:
        size = os.path.getsize(logfile)
        reset = offset < 0 or offset > size or size - offset > LOG_TAIL or number not in [0, state.logNumber]
        start = max(0, size - LOG_TAIL) if reset else offset
        with open(logfile, 'rb') as f:
            f.seek(start)
            data = f.read(size - start)
    except OSError as e:
        return {'enabled': True, 'file': logfile, 'previous': previous, 'error': str(e)}
    truncated = reset and start > 0
    if truncated:  # Starts part way through a line
        skip = data.find(b'\n') + 1
        start, data = start + skip, data[skip:]
    data = data[:data.rfind(b'\n') + 1]  # A line still being written comes next time
    return {'enabled': True, 'file': logfile, 'number': state.logNumber, 'previous': previous,
            'offset': start + len(data), 'reset': reset, 'truncated': truncated,
            'text': data.decode('utf-8', errors='replace').replace('\r\n', '\n')}


def files_in(folder, extensions):
    try:
        return [os.path.join(folder, f) for f in os.listdir(folder) if os.path.splitext(f)[1].lower() in extensions]
    except OSError:
        return []


def subfolders(folder):
    # The folders whose files count for a folder: itself, the images and videos folders of a camera folder,
    # and those of each camera in a print's folder (<print>/CameraN/images and <print>/CameraN/videos)
    if dl3.cameraFolder(folder):
        cameras = [folder]
    else:
        try:
            cameras = [os.path.join(folder, n) for n in os.listdir(folder) if dl3.cameraFolder(n) and os.path.isdir(os.path.join(folder, n))]
        except OSError as e:
            logger.info('Subdirectory error:' + str(e))
            cameras = []
    return [folder] + [os.path.join(c, sub) for c in cameras for sub in ['images', 'videos']]


def folder_images(folder, jpegfiles):
    # The images (full paths) in a folder - for a print's folder, those in its camera folders too
    found = []
    for sub in subfolders(folder):
        found += files_in(sub, jpegfiles)
    return sorted(found, key=os.path.basename)


def folder_videos(folder):
    # How many videos are in a folder - for a print's folder, those in its camera folders too
    return sum(len(files_in(sub, ['.mp4'])) for sub in subfolders(folder))


def thumbnail(imageFiles):
    # The latest Camera1 image (or the latest image if there is no Camera1 image)
    camera1 = [f for f in imageFiles if os.path.basename(f).startswith('Camera1_')]
    return (camera1 or imageFiles)[-1]


def get_file(path):
    if not readable(path):
        return refused(path)
    if not os.path.isfile(path):
        return PlainTextResponse('Requested file ' + path + ' is not a file.', status_code=404)
    logger.debug('Trying to get file ' + path)
    fn = os.path.basename(path)
    if fn.endswith('.log'):
        return FileResponse(path, filename=fn)  # must be downloaded
    return FileResponse(path, filename=fn, content_disposition_type='inline')  # Can be displayed in browser


def make_video(path, xtratime, cameras=None):
    if not in_image_folder(path, top_allowed=False):
        return 'Only folders in the image folder can be made into a video'
    return dl3.startMakeVideo(path, xtratime, False, cameras) or ''  # False => waits for the video


###########################
# Settings - duetLapse3.json
###########################

# Sections of DEFAULTS shown on their own tab instead of the Config tab
cameraSection = 'Camera'  # Cameras tab
videoSections = ['Video']  # Video tab
tabSections = {'video': videoSections, 'capture': ['Capture', 'Pause'], 'execution': ['Execution'], 'files': ['Files']}  # Every other section is on the Config tab
cameraUrls = ['camera1_url', 'camera2_url']  # Camera1, Camera2
cameraEnables = ['camera1_on', 'camera2_on']


def config_values():
    # ({setting: value} from duetLapse3.json, error message or '')
    try:
        config = dl3.readConfig(state.configfile)
    except (OSError, ValueError) as e:
        return {}, Message('settingsUnreadableDefaults', 'Could not read the settings file - showing the defaults. ' + str(e), error=str(e))
    return {k: dl3.newValue(k, v) for section in config.values() if isinstance(section, dict) for k, v in section.items()}, ''


# The printer password is never sent to the page: when there is one, this is sent instead, and it keeps the
# saved password when it comes back.  Blank means no password, so it can't be used for that
PASSWORD_KEPT = '\u2022' * 8


def hide_password(key, value):
    return PASSWORD_KEPT if key == 'duet_password' and value not in ['', None] else value


def kept_password(settings):
    # settings without the password if it is the placeholder - the saved one is kept
    return {k: v for k, v in settings.items() if not (k == 'duet_password' and v == PASSWORD_KEPT)}


def printer_host(address):
    # The host of a duet_ip setting - without the port the old way allowed (host:port).  Blank = this computer
    address = str(address or '').strip().lower()
    return address.rsplit(':', 1)[0] if address.count(':') == 1 else address


def password_needed(settings, kept):
    # A saved password is only kept for the printer it was saved for: if duet_ip changes to another host, it must be
    # entered again - otherwise it would be sent to the new address.  kept: the password is not being given now.
    # The default password and no password aren't secret, so they are kept anyway
    if not kept or 'duet_ip' not in settings:
        return {}
    values, _ = config_values()
    default = dl3.DEFAULTS['Environment']
    saved = values.get('duet_password', default['duet_password'])
    known = [printer_host(values.get('duet_ip', default['duet_ip'])), printer_host(state.duet)]  # As saved, and in use (e.g. blank = this computer's address)
    if saved in ['', default['duet_password']] or printer_host(settings['duet_ip']) in known:
        return {}
    return {'duet_password': Message('passwordNeeded', 'Enter the printer password again - the printer address has changed')}


def setting_type(key, default):
    if isinstance(default, bool):  # Before int - bool is a kind of int
        return 'bool'
    if isinstance(default, int):
        return 'int'
    if isinstance(default, list):
        return 'list'
    if key == 'duet_password':
        return 'password'
    return 'str'


def settings_data(names):
    # The settings in the named sections of DEFAULTS - their values, type and choices.  Labels and descriptions are in the page (ui/src/locales)
    # inUse: the values in use, where they can differ from the saved ones - blank image_dir = the settings folder,
    # blank duet_ip = this computer, UI_port 0 = the free port that was picked
    inUse = {'image_dir': state.image_dir, 'duet_ip': state.duet, 'UI_port': state.port}
    values, error = config_values()
    sections = []
    for name in names:
        settings = []
        for key, default in dl3.DEFAULTS[name].items():
            value = values.get(key, default)
            used = inUse.get(key)
            settings.append({'key': key, 'value': hide_password(key, value), 'default': hide_password(key, default),
                             'type': setting_type(key, default), 'choices': dl3.CHOICES.get(key),
                             'readonly': key in dl3.configExtras,
                             'inUse': used if used is not None and str(used) != str(value) else None})  # Only when it differs
        sections.append({'name': name, 'settings': settings})
    return {'error': error, 'errorCode': coded(error), 'sections': sections}


def tab_sections(tab):
    if tab in tabSections:
        return tabSections[tab]
    elsewhere = [cameraSection] + [name for names in tabSections.values() for name in names]
    return [name for name in dl3.DEFAULTS if name not in elsewhere]


def update_config_file(settings):
    # Check every value in settings, then save them all to duetLapse3.json - or nothing if any are invalid
    # Settings stay in the section they are in.  Keys duetLapse3 does not know are kept
    # Returns {setting: error} ({} if saved) - '' is used for an error that is not about one setting
    try:
        config = dl3.readConfig(state.configfile)
    except (OSError, ValueError) as e:  # Missing, or failed its checksum - start again from the defaults
        logger.warning('The settings file could not be used: ' + str(e) + ' - saving to a new one made from the defaults')
        config = {section: dict(keys) for section, keys in dl3.DEFAULTS.items()}
    location = {key: name for name, section in config.items() if isinstance(section, dict) for key in section}

    errors = {}
    for section, keys in dl3.DEFAULTS.items():
        for key, default in keys.items():
            if key in dl3.configExtras or key not in settings:
                continue
            try:
                value = dl3.checkSetting(key, settings[key], default)
            except ValueError as e:
                errors[key] = e.args[0]  # A Message
                continue
            config.setdefault(location.get(key, section), {})[key] = value

    if errors:
        return errors
    if {'park', 'park_xy', 'capture_on', 'capture_seconds'} & set(settings):  # Settings that can't be used together - some may be on another tab
        merged = dl3.flatDefaults()
        for section in config.values():
            merged.update(section)
        conflict = dl3.settingsConflict(merged)
        if conflict:
            return {'': conflict}
    try:
        dl3.writeConfig(state.configfile, config)
    except OSError as e:
        return {'': str(e)}
    logger.info('Settings saved to ' + state.configfile + ': ' + ', '.join(settings))
    state.settingsVersion += 1
    return {}


def save_result(errors, success):
    # The reply to a save - 400 with the errors if nothing was saved.  The codes let the page show the messages in its language
    if errors:
        message = Message('notSavedInvalid', 'Not saved - some settings are invalid')
        errorCodes = {key: coded(text) for key, text in errors.items() if coded(text)}
        return JSONResponse({'saved': False, 'errors': errors, 'errorCodes': errorCodes, 'message': message, 'messageCode': coded(message)}, status_code=400)
    return {'saved': True, 'errors': {}, 'errorCodes': {}, 'message': success, 'messageCode': coded(success)}


def save_config(settings):
    # Save the settings to duetLapse3.json and use them straight away - apart from those that have to wait (see dl3.useSettings)
    settings = kept_password(settings)
    errors = port_errors(settings) or password_needed(settings, 'duet_password' not in settings) or update_config_file(settings)
    if errors:
        return save_result(errors, '')
    values, _ = config_values()  # As saved - with the settings they must not conflict with, which may be on another tab
    defaults = dl3.flatDefaults()
    keys = set(settings) | ({'park', 'park_xy', 'capture_on'} if {'park', 'park_xy', 'capture_on'} & set(settings) else set())
    keys = [key for key in defaults if key in keys and key not in dl3.configExtras]
    oldPort = state.port
    waiting, atStart, failed = dl3.useSettings({key: dl3.checkSetting(key, values.get(key, defaults[key]), defaults[key]) for key in keys})
    moveTo = values.get('UI_port') if 'UI_port' in keys and values.get('UI_port') not in [0, oldPort] else None
    if failed:
        message = Message('savedFolderFailed', 'Saved, but the image folder could not be used - see the log. The other changes are in use now.')
    elif waiting:
        message = Message('savedSomeWaiting', 'Saved. The changes are in use now, apart from ' + ', '.join(waiting) + ': they take effect when the print completes.',
                          keys=waiting)
    elif atStart:
        message = Message('savedSomeAtStart', 'Saved. The changes are in use now, apart from ' + ', '.join(atStart) + ': they are used the next time duetLapse3 starts.',
                          keys=atStart)
    elif moveTo:
        message = Message('savedMoving', 'Saved. The changes are in use now, and the page is moving to port ' + str(moveTo) + '.', port=moveTo)
    else:
        message = Message('savedInUse', 'Saved. The changes are in use now.')
    result = save_result({}, message)
    result['moveTo'] = moveTo
    return result


def port_errors(settings):
    # A new UI_port must be free - the page moves there when it is saved
    try:
        port = int(settings.get('UI_port') or 0)
    except (TypeError, ValueError):
        return {}  # Reported when the values are checked
    if port in [0, state.port] or not dl3.portInUse(state.ip, port):
        return {}
    return {'UI_port': Message('portInUse', 'Port ' + str(port) + ' is already in use', port=port)}


def video_length_errors(settings):
    # min_video_seconds can't be more than video_length (unless video_length is 0 - off)
    values, _ = config_values()
    defaults = dl3.flatDefaults()
    try:
        minvideo = dl3.checkSetting('min_video_seconds', settings.get('min_video_seconds', values.get('min_video_seconds', defaults['min_video_seconds'])), defaults['min_video_seconds'])
        maxvideo = dl3.checkSetting('video_length', settings.get('video_length', values.get('video_length', defaults['video_length'])), defaults['video_length'])
    except ValueError:
        return {}  # Reported when the values are checked
    if maxvideo > 0 and minvideo > maxvideo:
        return {'min_video_seconds': Message('minvideoTooBig', 'Minimum video length (' + str(minvideo) + ') can not be more than Maximum video length (' + str(maxvideo) + ')', min=minvideo, max=maxvideo),
                'video_length': Message('maxvideoTooSmall', 'Maximum video length must be 0 (off) or at least Minimum video length (' + str(minvideo) + ')', min=minvideo)}
    return {}


def save_video(settings):
    # Save the Video settings to duetLapse3.json and use them straight away
    keys = [key for section in videoSections for key in dl3.DEFAULTS[section]]
    settings = {key: value for key, value in settings.items() if key in keys}
    errors = video_length_errors(settings)
    if not errors:
        errors = update_config_file(settings)
    if not errors:
        defaults = dl3.flatDefaults()
        for key, value in settings.items():
            value = dl3.checkSetting(key, value, defaults[key])  # Already checked - this converts it
            if key == 'fps':
                dl3.changeFps(value)
            elif key == 'min_video_seconds':
                dl3.changeMinvideo(value)
            elif key == 'video_length':
                dl3.changeMaxvideo(value)
            elif getattr(state, key) != value:
                logger.info(key + ' changed to ' + str(value))
                setattr(state, key, value)
        if state.video_length > 0 and state.video_length < state.min_video_seconds:  # As at startup
            state.video_length = state.min_video_seconds
    return save_result(errors, Message('savedVideo', 'Saved. The video settings are in use now.'))


def connect_printer(settings):
    # New printer settings (duet_ip, duet_port, duet_password) from the page while the printer is not connected:
    # save them to duetLapse3.json, use them, and try to connect at once.  A blank password keeps the one in use
    if state.connectionState:
        message = Message('alreadyConnected', 'Already connected to the printer')
        return JSONResponse({'saved': False, 'errors': {}, 'errorCodes': {}, 'message': message, 'messageCode': coded(message)}, status_code=409)
    settings = {k: v for k, v in kept_password(settings).items() if k in ['duet_ip', 'duet_port', 'duet_password'] and not (k == 'duet_password' and v in ['', None])}
    errors = password_needed(settings, 'duet_password' not in settings) or update_config_file(settings)
    if errors:
        return save_result(errors, '')
    dl3.printerChanged({k: dl3.checkSetting(k, v, dl3.DEFAULTS['Environment'][k]) for k, v in settings.items()})
    return save_result({}, Message('savedConnecting', 'Saved - connecting to the printer at ' + duet_printer.printerAddress(), printer=duet_printer.printerAddress()))


# A login in a camera url (http://user:password@host/...) - the password is never sent to the page.  PASSWORD_KEPT is
# sent instead, and replaced by the saved password (for the same user) when it comes back
CAMERA_LOGIN = re.compile(r'\A([A-Za-z][A-Za-z0-9+.-]*://[^/@:]*:)([^/@]*)@')  # Only at the start - not e.g. in the query


def mask_camera_url(url):
    return CAMERA_LOGIN.sub(lambda m: m.group(1) + (PASSWORD_KEPT if m.group(2) else '') + '@', url, count=1)


def camera_login_for(url):
    # (scheme, user, host, port) - a saved password is only used for the same camera login, never sent to another host
    try:
        u = urllib.parse.urlsplit(url)
        return u.scheme.lower(), u.username, (u.hostname or '').lower(), u.port
    except ValueError:  # e.g. a port that isn't a number
        return None


def unmask_camera_url(url, saved):
    # url with PASSWORD_KEPT replaced by the password of a saved url for the same scheme, user, host and port
    m = CAMERA_LOGIN.match(url)
    if not m or m.group(2) != PASSWORD_KEPT:
        return url
    wanted = camera_login_for(url)
    for other in saved:
        o = CAMERA_LOGIN.match(other or '')
        if o and o.group(2) != PASSWORD_KEPT and wanted is not None and camera_login_for(other) == wanted:
            return m.group(1) + o.group(2) + '@' + url[m.end():]
    return url


def saved_camera_urls(first=None):
    # The camera urls saved and in use - first (a setting name) first
    values, _ = config_values()
    keys = ([first] if first else []) + [k for k in cameraUrls if k != first]
    return [values.get(k, '') for k in keys] + [getattr(state, k) or '' for k in keys]


def cameras_data():
    values, error = config_values()
    return {'error': error, 'errorCode': coded(error),
            'cameras': [{'number': number, 'key': key, 'url': mask_camera_url(values.get(key, '')),
                         'enableKey': cameraEnables[number - 1], 'enabled': values.get(cameraEnables[number - 1], True) is not False}
                        for number, key in enumerate(cameraUrls, start=1)]}


def save_cameras(settings):
    # Save the camera urls to duetLapse3.json and use them straight away
    urls = {key: unmask_camera_url(str(settings.get(key, '')).strip(), saved_camera_urls(key)) for key in cameraUrls}
    errors = {}
    if state.camera1_on and not camera.is_http_url(urls['camera1_url']):
        errors['camera1_url'] = Message('camera1Needed', 'Camera1 needs an http url (a snapshot url or an MJPEG stream url) - or switch it off')
    elif urls['camera1_url'] != '' and not camera.is_http_url(urls['camera1_url']):
        errors['camera1_url'] = Message('camera1NotHttp', 'Camera1 url must be an http url, or blank')
    if urls['camera2_url'] != '' and not camera.is_http_url(urls['camera2_url']):
        errors['camera2_url'] = Message('camera2NotHttp', 'Camera2 url must be an http url, or blank for no second camera')
    if not errors:
        errors = update_config_file(urls)
    if not errors:
        for key, url in urls.items():
            if getattr(state, key) != url:
                logger.info(key + ' changed to ' + mask_camera_url(url))
                setattr(state, key, url)
    return save_result(errors, Message('savedCameras', 'Saved. The cameras are in use now.'))


def enable_camera(key, enabled):
    # Switch a camera on or off - saved to duetLapse3.json and used straight away
    if key not in cameraEnables:
        return JSONResponse({'saved': False, 'errors': {'': 'Unknown camera ' + str(key)}, 'message': 'Not saved'}, status_code=400)
    try:
        enabled = dl3.checkSetting(key, enabled, True)  # true / false - the text "false" is false
    except ValueError as e:
        return save_result({key: e.args[0]}, '')
    errors = update_config_file({key: enabled})
    if not errors:
        setattr(state, key, enabled)
        logger.info('Camera' + key[-1] + (' switched on' if enabled else ' switched off'))
    camera = 'Camera' + key[-1]
    if enabled:
        return save_result(errors, Message('cameraOn', camera + ' is on', camera=camera))
    return save_result(errors, Message('cameraOff', camera + ' is off - no images will be taken from it', camera=camera))


def preview_image(url):
    if not camera.is_http_url(url):
        return PlainTextResponse('Not an http url', status_code=400)
    data = camera.fetch_image(url)  # The same capture as the time lapse
    if data is None:
        return PlainTextResponse('No image from ' + mask_camera_url(url), status_code=502)
    return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


###########################
# Commands
###########################

def update_command(command):
    # start / stop / pause / continue / printcomplete - carried out by the control loop, one at a time.
    # Wait (up to 10 seconds) until it is done, so the page shows the new state.  terminate - at once, in any state
    if command == 'terminate':
        terminate_process()

    elif command == state.action or (command == 'stop' and state.action == 'stopped'):  # Nothing to do
        logger.info('Already in ' + state.action + ' state')

    elif command in dl3.allowedNextAction(state.action):
        done = threading.Event()
        dl3.queueAction(command, done)
        done.wait(10)

    else:
        logger.info('The requested action: ' + command + ' is not available at this time')
        logger.info('The current state is: ' + state.action)
    return


def terminate_process():
    # Terminate straight away, without a video
    if state.plugin:
        duet_printer.stopPlugin(state.apiModel, 'duetLapse3')
    else:
        dl3.quitForcibly()


###########################
# The page
# The routes are plain def (not async) so FastAPI runs them in a thread - several of them wait
###########################

@functools.lru_cache(maxsize=4)
def frame_ancestors(ip, printer, settings):
    # Only DWC may show the page in a frame - not another web site, which could trick clicks on it (clickjacking).
    # DWC is on this computer (the plugin) or on the printer: by any of their names, on any port.  Cached - the names
    # need DNS lookups - until the addresses change
    printerHost = printer.rsplit(':', 1)[0] if printer.count(':') == 1 else printer
    savedHost = (state.printerSettings or [''])[0]
    hostname = socket.gethostname()
    try:
        fqdn = socket.getfqdn()
    except OSError:
        fqdn = ''
    names = [ip, printerHost, str(savedHost).rsplit(':', 1)[0], hostname, hostname + '.local', fqdn, 'localhost', '127.0.0.1']
    names = sorted({n for n in names if n and re.fullmatch(r'[A-Za-z0-9._-]+', n)})
    sources = ' '.join(scheme + '://' + n + ':*' for n in names for scheme in ['http', 'https'])
    return "frame-ancestors 'self' " + sources


async def frame_header(request, call_next):
    # Middleware: every html page (the page itself, and FastAPI's /docs) can only be framed by DWC - see frame_ancestors
    response = await call_next(request)
    if response.headers.get('content-type', '').startswith('text/html'):
        response.headers['Content-Security-Policy'] = await run_in_threadpool(
            frame_ancestors, state.ip, duet_printer.printerAddress(), str(state.printerSettings))  # Can need DNS lookups
    return response


@router.get('/')
@router.get('/index')  # Same as duetPrintGuard
def index(request: Request):
    # Other query parameters (e.g. ?theme=dark&mobile=true from the DWC page) are for the page
    if any(api in legacyApis for api in request.query_params):
        return legacy_api(request)  # The older ?<api>=<value> form
    page = os.path.join(appDir, 'index.html')
    if not os.path.isfile(page):
        return PlainTextResponse('The duetLapse3 page has not been built - see ui/README.md', status_code=500)
    return FileResponse(page, headers={'Cache-Control': 'no-cache'})  # So an updated plugin's page is used


@router.get('/api/status')
def api_status():
    return status_data()


# Server-Sent Events: the page keeps this open and is sent each change as it happens, instead of asking every few seconds.
#   status   - /api/status, whenever any of it changes
#   files    - {version} - files were deleted or zipped (captured images and videos come with the status)
#   settings - {version} - the settings were saved
#   log      - {number, size} - the logfile has grown, or a new one started
# Checked once a second; nothing is sent while nothing changes, apart from a comment every 15 seconds to keep the connection open
EVENT_CHECK = 1     # seconds
EVENT_KEEPALIVE = 15


def event_data():
    return {'status': status_data(), 'files': {'version': state.filesVersion}, 'settings': {'version': state.settingsVersion},
            'log': {'number': state.logNumber, 'size': log_size()}}


async def event_stream():
    sent = {}
    quiet = 0
    while not getattr(state.listener, 'should_exit', False):  # Ends when duetLapse3 stops, so shutdown doesn't wait for it
        try:
            data = {name: json.dumps(value) for name, value in event_data().items()}
        except Exception as e:  # e.g. part of the state changing while it is read - try again next time
            logger.debug('Event data not ready: ' + str(e))
            data = {}
        changed = [name for name, text in data.items() if sent.get(name) != text]
        if changed:
            for name in changed:
                yield 'event: ' + name + '\ndata: ' + data[name] + '\n\n'
                sent[name] = data[name]
            quiet = 0
        elif quiet >= EVENT_KEEPALIVE:
            yield ': keepalive\n\n'
            quiet = 0
        await asyncio.sleep(EVENT_CHECK)
        quiet += EVENT_CHECK


@router.get('/api/events')
async def api_events():
    return StreamingResponse(event_stream(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})  # No buffering by a proxy


@router.get('/api/log')
def api_log(offset: int = -1, number: int = 0, previous: bool = False):  # offset -1 = the end of the logfile.  number - the logfile offset is in, 0 = whichever is current.  previous - the logfile from the run before this one
    return log_data(offset, number, previous)


@router.get('/api/files')
def api_files(path: str = ''):  # '' = the top folder
    if path != '' and not in_image_folder(path):
        return JSONResponse({'detail': 'Only folders in the image folder can be listed'}, status_code=403)
    data = files_data(path)
    if data is None:
        return JSONResponse({'detail': 'Requested path ' + path + ' is not a folder.'}, status_code=404)
    return data


@router.get('/api/settings')
def api_settings(tab: str = 'config'):  # config, capture, execution, files or video
    return settings_data(tab_sections(tab))


@router.get('/api/cameras')
def api_cameras():
    return cameras_data()


@router.post('/config/save')
def config_save(settings: dict = Body(...)):  # {setting: value}
    return save_config(settings)


@router.post('/settings/alert/clear')
def settings_alert_clear():
    state.settingsAlert = ''
    return {}


@router.post('/video/save')
def video_save(settings: dict = Body(...)):  # {setting: value}
    return save_video(settings)


@router.post('/printer/connect')
def printer_connect(settings: dict = Body(...)):  # {duet_ip: address, duet_port: port, duet_password: password ('' = keep)}
    return connect_printer(settings)


@router.post('/cameras/save')
def cameras_save(settings: dict = Body(...)):  # {camera1_url: url, camera2_url: url}
    return save_cameras(settings)


@router.post('/cameras/enable')
def cameras_enable(settings: dict = Body(...)):  # {key: camera1_on | camera2_on, enabled: true | false}
    return enable_camera(settings.get('key'), settings.get('enabled'))


@router.get('/camera/preview')
def camera_preview(url: str):  # One image from the camera url, fetched by duetLapse3
    return preview_image(unmask_camera_url(url, saved_camera_urls()))


@router.get('/camera/snapshot')
def camera_snapshot(camera: int = 1):  # One image now from camera 1 or 2, if it is in use - its url stays on this computer
    url = dl3.cameraUrl(camera) if camera in [1, 2] else ''
    if url == '':
        return PlainTextResponse('Camera' + str(camera) + ' is not in use', status_code=404)
    return preview_image(url)


###########################
# Actions
###########################

@router.get('/command/{command}')
def command(command: str):  # start, stop, pause, continue, printcomplete or terminate
    update_command(command)
    return Response(status_code=204)


@router.get('/change')
def change(request: Request):  # ?capture_seconds=30&park=True - used straight away, not saved
    errors = dl3.changeSettings(dict(request.query_params))
    if errors:
        return JSONResponse({'changed': False, 'errors': errors, 'errorCodes': {key: coded(text) for key, text in errors.items() if coded(text)}}, status_code=400)
    return {'changed': True, 'errors': {}, 'errorCodes': {}}


@router.get('/snapshot', response_class=PlainTextResponse)
def snapshot(camera: int = 0):  # camera 1 or 2 makes a video for that camera only - default both
    if state.workingDirStatus != -1:
        return make_video(state.workingDir, False, ['Camera' + str(camera)] if camera in [1, 2] else None)  # False => no end_hold
    return 'There are no images captured yet.\nTry again later.'


@router.get('/makevideo', response_class=PlainTextResponse)
def makevideo(path: str, xtratime: bool = False):
    return make_video(path, xtratime)


@router.get('/videosettings')
def videosettings(fps: str = None, minvideo: str = None, maxvideo: str = None):
    if fps is not None:
        dl3.changeFps(fps)
    if minvideo is not None:
        dl3.changeMinvideo(minvideo)
    if maxvideo is not None:
        dl3.changeMaxvideo(maxvideo)
    return Response(status_code=204)


@router.get('/delete')
def delete(path: str):
    return delete_path(path) or Response(status_code=204)


@router.get('/zip')
def zip_folder(path: str):
    return zip_path(path) or Response(status_code=204)


@router.get('/getfile')
def getfile(path: str):
    return get_file(path)


###########################
# The older API - http://<ip>:<port>/?<api>=<value>
###########################

# Calls that return something
legacyPages = {
    'snapshot': lambda args: snapshot(),
    'video': lambda args: legacy_video(args),  # ?video=<path>&video=True|False
}

# Calls that only do something
legacyActions = {
    'command': lambda args: update_command(args),
    'delete': lambda args: delete_path(args),
    'zip': lambda args: zip_path(args),
    'fps': lambda args: dl3.changeFps(args),
    'minvideo': lambda args: dl3.changeMinvideo(args),
    'maxvideo': lambda args: dl3.changeMaxvideo(args),
}


legacyApis = set(legacyPages) | set(legacyActions) | {'getfile'}


def legacy_video(args):
    # ?video=<path> or ?video=<path>&video=True|False (True = add end_hold)
    if isinstance(args, str):
        return make_video(args, False)
    return make_video(args[0], args[1] == 'True')


def legacy_api(request):
    query = urllib.parse.parse_qs(request.url.query)
    logger.debug('!!!!! http call: ' + str(query) + ' !!!!!')
    result = None
    for api, value in query.items():
        args = value[0] if len(value) == 1 else value
        if api == 'getfile':
            return get_file(value[0])
        elif api in legacyPages:
            result = legacyPages[api](args)
        elif api in legacyActions:
            reply = legacyActions[api](value[0] if api in ['delete', 'zip'] else args)
            if isinstance(reply, Response):  # Refused
                return reply
    if result is not None:
        return PlainTextResponse(result)
    return Response(status_code=204)
