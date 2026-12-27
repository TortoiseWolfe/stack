#
# SPDX-FileCopyrightText: 2023 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
#

"""
Module to join a call with a browser.
"""

import hashlib
import hmac
import json
import re
import threading
from datetime import datetime
from secrets import token_urlsafe
from shutil import disk_usage
from time import sleep

import websocket
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chrome.webdriver import WebDriver as ChromeDriver
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.firefox.service import Service as FirefoxService
from selenium.webdriver.firefox.webdriver import WebDriver as FirefoxDriver

from .Config import config

class BiDiLogsHelper:
    """
    Helper class to get browser logs using the BiDi protocol.

    A new thread is started by each object to receive the logs, so they can be
    printed in real time even if the main thread is waiting for some script to
    finish.
    """

    def __init__(self, driver, parentLogger):
        if not 'webSocketUrl' in driver.capabilities:
            raise Exception('webSocketUrl not found in capabilities')

        self._logger = parentLogger.getChild('BiDiLogsHelper')

        self.realtimeLogsEnabled = False
        self.pendingLogs = []
        self.logsLock = threading.Lock()

        # Web socket connection is rejected by Firefox with "Bad request" if
        # "Origin" header is present; logs show:
        # "The handshake request has incorrect Origin header".
        self.websocket = websocket.create_connection(driver.capabilities['webSocketUrl'], suppress_origin=True)

        self.websocket.send(json.dumps({
            'id': 1,
            'method': 'session.subscribe',
            'params': {
                'events': ['log.entryAdded'],
            },
        }))

        self.initialLogsLock = threading.Lock()
        # pylint: disable=consider-using-with
        self.initialLogsLock.acquire()

        self.loggingThread = threading.Thread(target=self._processLogEvents, daemon=True)
        self.loggingThread.start()

        # Do not return until the existing logs were fetched, except if it is
        # taking too long.
        # pylint: disable=consider-using-with
        self.initialLogsLock.acquire(timeout=10)

    def __del__(self):
        if self.websocket:
            self.websocket.close()

        if self.loggingThread:
            self.loggingThread.join()

    def _messageFromEvent(self, event):
        if not 'params' in event:
            return '???'

        method = ''
        if 'method' in event['params']:
            method = event['params']['method']
        elif 'level' in event['params']:
            method = event['params']['level'] if event['params']['level'] != 'warning' else 'warn'

        text = ''
        if 'text' in event['params']:
            text = event['params']['text']

        time = '??:??:??'
        if 'timestamp' in event['params']:
            timestamp = event['params']['timestamp']

            # JavaScript timestamps are millisecond based, Python timestamps
            # are second based.
            time = datetime.fromtimestamp(timestamp / 1000).strftime('%H:%M:%S')

        methodShort = '?'
        if method == 'error':
            methodShort = 'E'
        elif method == 'warn':
            methodShort = 'W'
        elif method == 'log':
            methodShort = 'L'
        elif method == 'info':
            methodShort = 'I'
        elif method == 'debug':
            methodShort = 'D'

        return time + ' ' + methodShort + ' ' + text

    def _processLogEvents(self):
        while True:
            try:
                event = json.loads(self.websocket.recv())
            except:
                self._logger.debug('BiDi WebSocket closed')
                return

            if 'id' in event and event['id'] == 1:
                self.initialLogsLock.release()
                continue

            if not 'method' in event or event['method'] != 'log.entryAdded':
                continue

            message = self._messageFromEvent(event)

            with self.logsLock:
                if self.realtimeLogsEnabled:
                    self._logger.debug(message)
                else:
                    self.pendingLogs.append(message)

    def clearLogs(self):
        """
        Clears, without printing, the logs received while realtime logs were not
        enabled.
        """

        with self.logsLock:
            self.pendingLogs = []

    def printLogs(self):
        """
        Prints the logs received while realtime logs were not enabled.

        The logs are cleared after printing them.
        """

        with self.logsLock:
            for log in self.pendingLogs:
                self._logger.debug(log)

            self.pendingLogs = []

    def setRealtimeLogsEnabled(self, realtimeLogsEnabled):
        """
        Enable or disable realtime logs.

        If logs are received while realtime logs are not enabled they can be
        printed using "printLogs()".
        """

        with self.logsLock:
            self.realtimeLogsEnabled = realtimeLogsEnabled


class SeleniumHelper:
    """
    Helper class to start a browser and execute scripts in it using WebDriver.

    The browser is expected to be available in the local system.
    """

    def __init__(self, parentLogger, acceptInsecureCerts):
        self._parentLogger = parentLogger
        self._logger = parentLogger.getChild('SeleniumHelper')

        self._acceptInsecureCerts = acceptInsecureCerts

        self.driver = None
        self.bidiLogsHelper = None

    def __del__(self):
        if self.driver:
            # The session must be explicitly quit to remove the temporary files
            # created in "/tmp".
            self.driver.quit()

    def startChrome(self, width, height, env, driverPath, browserPath):
        """
        Starts a Chrome instance.

        Will use Chromium if Google Chrome is not installed.

        :param width: the width of the browser window.
        :param height: the height of the browser window.
        :param env: the environment variables, including the display to start
                    the browser in.
        :param driverPath: the path to override the default chromedriver.
        :param browserPath: the path to override the default Google Chrome or
                            Chromium executable.
        """

        options = ChromeOptions()

        options.set_capability('acceptInsecureCerts', self._acceptInsecureCerts)

        # "webSocketUrl" is needed for BiDi.
        options.set_capability('webSocketUrl', True)

        options.add_argument('--use-fake-ui-for-media-stream')

        # Allow to play media without user interaction.
        options.add_argument('--autoplay-policy=no-user-gesture-required')

        options.add_argument('--kiosk')
        options.add_argument(f'--window-size={width},{height}')
        options.add_argument('--disable-infobars')
        options.add_experimental_option("excludeSwitches", ["enable-automation"])

        if disk_usage('/dev/shm').free < 2147483648:
            self._logger.info('Less than 2 GiB available in "/dev/shm", usage disabled')
            options.add_argument("--disable-dev-shm-usage")

        if disk_usage('/tmp').free < 134217728:
            self._logger.warning('Less than 128 MiB available in "/tmp", strange failures may occur')

        service = ChromeService(
            env=env,
            executable_path=driverPath,
        )

        if browserPath:
            options.binary_location = browserPath

        self.driver = ChromeDriver(
            options=options,
            service=service,
        )

        self.bidiLogsHelper = BiDiLogsHelper(self.driver, self._parentLogger)

    def startFirefox(self, width, height, env, driverPath, browserPath):
        """
        Starts a Firefox instance.

        :param width: the width of the browser window.
        :param height: the height of the browser window.
        :param env: the environment variables, including the display to start
                    the browser in.
        :param driverPath: the path to override the default geckodriver.
        :param browserPath: the path to override the default Firefox executable.
        """

        options = FirefoxOptions()

        options.set_capability('acceptInsecureCerts', self._acceptInsecureCerts)

        # "webSocketUrl" is needed for BiDi; this should be set already by
        # default, but just in case.
        options.set_capability('webSocketUrl', True)
        # In Firefox < 101 BiDi protocol was not enabled by default, although it
        # works fine for getting the logs with Firefox 99, so it is explicitly
        # enabled.
        # https://bugzilla.mozilla.org/show_bug.cgi?id=1753997
        options.set_preference('remote.active-protocols', 3)

        options.set_preference('media.navigator.permission.disabled', True)

        # Allow to play media without user interaction.
        options.set_preference('media.autoplay.default', 0)

        options.add_argument('--kiosk')
        options.add_argument(f'--width={width}')
        options.add_argument(f'--height={height}')

        if disk_usage('/tmp').free < 134217728:
            self._logger.warning('Less than 128 MiB available in "/tmp", strange failures may occur')

        service = FirefoxService(
            env=env,
            executable_path=driverPath,
        )

        if browserPath:
            options.binary_location = browserPath

        self.driver = FirefoxDriver(
            options=options,
            service=service,
        )

        self.bidiLogsHelper = BiDiLogsHelper(self.driver, self._parentLogger)

    def clearLogs(self):
        """
        Clears browser logs not printed yet.

        This does not affect the logs in the browser itself, only the ones
        received by the SeleniumHelper.
        """

        if self.bidiLogsHelper:
            self.bidiLogsHelper.clearLogs()
            return

        self.driver.get_log('browser')

    def printLogs(self):
        """
        Prints browser logs received since last print.

        These logs do not include realtime logs, as they are printed as soon as
        they are received.
        """

        if self.bidiLogsHelper:
            self.bidiLogsHelper.printLogs()
            return

        for log in self.driver.get_log('browser'):
            self._logger.debug(log['message'])

    def execute(self, script):
        """
        Executes the given script.

        If the script contains asynchronous code "executeAsync()" should be used
        instead to properly wait until the asynchronous code finished before
        returning.

        Technically Chrome (unlike Firefox) works as expected with something
        like "execute('await someFunctionCall(); await anotherFunctionCall()'",
        but "executeAsync" has to be used instead for something like
        "someFunctionReturningAPromise().then(() => { more code })").

        If realtime logs are available logs are printed as soon as they are
        received. Otherwise they will be printed once the script has finished.

        The value returned by the script will be in turn returned by this
        function; the type will be respected and adjusted as needed (so a
        JavaScript string is returned as a Python string, but a JavaScript
        object is returned as a Python dict). If nothing is returned by the
        script None will be returned.

        :return: the value returned by the script, or None
        """

        # Real time logs are enabled while the command is being executed.
        if self.bidiLogsHelper:
            self.printLogs()
            self.bidiLogsHelper.setRealtimeLogsEnabled(True)

        result = self.driver.execute_script(script)

        if self.bidiLogsHelper:
            # Give it some time to receive the last real time logs before
            # disabling them again.
            sleep(0.5)

            self.bidiLogsHelper.setRealtimeLogsEnabled(False)

        self.printLogs()

        return result

    def executeAsync(self, script):
        """
        Executes the given script asynchronously.

        This function should be used to execute JavaScript code that needs to
        wait for a promise to be fulfilled, either explicitly or through "await"
        calls.

        The script needs to explicitly signal that the execution has finished by
        calling "returnResolve()" (with or without a parameter). If
        "returnResolve()" is not called (no matter if with or without a
        parameter) the function will automatically return once all the root
        statements of the script were executed (which works as expected if using
        "await" calls, but not if the script includes something like
        "someFunctionReturningAPromise().then(() => { more code })"; in that
        case the script should be written as
        "someFunctionReturningAPromise().then(() => { more code; returnResolve() })").

        Similarly, exceptions thrown by a root statement (including "await"
        calls) will be propagated to the Python function. However, this does not
        work if the script includes something like
        "someFunctionReturningAPromise().catch(exception => { more code; throw exception })";
        in that case the script should be written as
        "someFunctionReturningAPromise().catch(exception => { more code; returnReject(exception) })".

        If realtime logs are available logs are printed as soon as they are
        received. Otherwise they will be printed once the script has finished.

        The value returned by the script will be in turn returned by this
        function; the type will be respected and adjusted as needed (so a
        JavaScript string is returned as a Python string, but a JavaScript
        object is returned as a Python dict). If nothing is returned by the
        script None will be returned.

        Note that the value returned by the script must be explicitly specified
        by calling "returnResolve(XXX)"; it is not possible to use "return XXX".

        :return: the value returned by the script, or None
        """

        # Real time logs are enabled while the command is being executed.
        if self.bidiLogsHelper:
            self.printLogs()
            self.bidiLogsHelper.setRealtimeLogsEnabled(True)

        # Add an explicit return point at the end of the script if none is
        # given.
        if re.search('returnResolve\\(.*\\)', script) is None:
            script += '; returnResolve()'

        # await is not valid in the root context in Firefox, so the script to be
        # executed needs to be wrapped in an async function.
        # Asynchronous scripts need to explicitly signal that they are finished
        # by invoking the callback injected as the last argument with a promise
        # and resolving or rejecting the promise.
        # https://w3c.github.io/webdriver/#dfn-execute-async-script
        script = 'promise = new Promise(async(returnResolve, returnReject) => { try { ' + script + ' } catch (exception) { returnReject(exception) } }); arguments[arguments.length - 1](promise)'

        result = self.driver.execute_async_script(script)

        if self.bidiLogsHelper:
            # Give it some time to receive the last real time logs before
            # disabling them again.
            sleep(0.5)

            self.bidiLogsHelper.setRealtimeLogsEnabled(False)

        self.printLogs()

        return result


class Participant():
    """
    Wrapper for a real participant in Talk.

    This wrapper exposes functions to use a real participant in a browser.
    """

    def __init__(self, browser, nextcloudUrl, width, height, env, driverPath, browserPath, parentLogger):
        """
        Starts a real participant in the given Nextcloud URL using the given
        browser.

        :param browser: currently only "firefox" is supported.
        :param nextcloudUrl: the URL of the Nextcloud instance to start the real
            participant in.
        :param width: the width of the browser window.
        :param height: the height of the browser window.
        :param env: the environment variables, including the display to start
                    the browser in.
        :param driverPath: the path to override the default Selenium driver.
        :param browserPath: the path to override the default browser executable.
        :param parentLogger: the parent logger to get a child from.
        """

        # URL should not contain a trailing '/', as that could lead to a double
        # '/' which may prevent Talk UI from loading as expected.
        self.nextcloudUrl = nextcloudUrl.rstrip('/')

        acceptInsecureCerts = config.getBackendSkipVerify(self.nextcloudUrl)

        self.seleniumHelper = SeleniumHelper(parentLogger, acceptInsecureCerts)
        self.logger = parentLogger.getChild('Participant')
        self.speakingLogJson = None

        if browser == 'chrome':
            self.seleniumHelper.startChrome(width, height, env, driverPath, browserPath)
        elif browser == 'firefox':
            self.seleniumHelper.startFirefox(width, height, env, driverPath, browserPath)
        else:
            raise Exception('Invalid browser: ' + browser)

    def joinCall(self, token):
        """
        Joins the call in the room with the given token.

        The participant will join as an internal client of the signaling server.

        :param token: the token of the room to join.
        """

        self.seleniumHelper.driver.get(self.nextcloudUrl + '/index.php/call/' + token + '/recording')

        secret = config.getBackendSecret(self.nextcloudUrl)
        if secret is None:
            raise Exception(f"No configured backend secret for {self.nextcloudUrl}")

        random = token_urlsafe(64)
        hmacValue = hmac.new(secret.encode(), random.encode(), hashlib.sha256)

        # If there are several signaling servers configured in Nextcloud the
        # signaling settings can change between different calls, so they need to
        # be got just once. The scripts are executed in their own scope, so
        # values have to be stored in the window object to be able to use them
        # later in another script.
        settings = self.seleniumHelper.executeAsync(f'''
            window.signalingSettings = await OCA.Talk.signalingGetSettingsForRecording('{token}', '{random}', '{hmacValue.hexdigest()}')
            returnResolve(window.signalingSettings)
        ''')

        secret = config.getSignalingSecret(settings['server'])
        if secret is None:
            raise Exception(f"No configured signaling secret for {settings['server']}")

        random = token_urlsafe(64)
        hmacValue = hmac.new(secret.encode(), random.encode(), hashlib.sha256)

        self.seleniumHelper.executeAsync(f'''
            await OCA.Talk.signalingJoinCallForRecording(
                '{token}',
                window.signalingSettings,
                {{
                    random: '{random}',
                    token: '{hmacValue.hexdigest()}',
                    backend: '{self.nextcloudUrl}',
                }}
            )
        ''')

        self.startSpeakingWatch()

    # Chattanooga Digital patch (card 113, ticket 66): note who is speaking and
    # when, so the transcript can carry names instead of voice numbers. Each
    # participant's browser sends "speaking" and "stoppedSpeaking" on the call's
    # data channel and the recorder's call page receives them per person, so two
    # people talking over each other are both noted. This listens to those
    # messages and keeps the changes in memory. A signed-in person's name is the
    # one the server holds for the account; anyone else is marked as a guest or
    # unverified. The name on the large speaker tile is noted too and used only
    # when no such message arrives. It never sends anything and any failure is
    # logged and ignored, so it cannot stop a recording.
    SPEAKING_WATCH_JS = r'''
        if (!window.__speakWatch) {
            const heard = []    // [ms, session id, 1 or 0] from the data channel
            const tile = []     // [ms, name, 1 or 0] from the large tile
            const typed = Object.create(null)    // session id -> name that browser sends
            const known = Object.create(null)    // session id -> what the server says of it
            const state = Object.create(null)    // session id -> 1 while speaking
            const starts = Object.create(null)   // person -> starts kept in heard
            const tiled = Object.create(null)    // tile name -> starts kept in tile
            const MAX_CHANGES = 40000            // many hours of talk; stops a flood of messages
            const MAX_EACH = 5000                // starts kept for any one person
            const MAX_OTHERS = 10000             // starts kept for all who are not signed in
            const MAX_NAME = 60                  // characters, mark included
            const diag = { events: 0, unnamed: 0, hooked: 0, peers: 0, from: '' }
            let others = 0
            let big = ''          // the name on the large tile
            let bigKept = false
            const remember = (id, name) => {
                if (id && typeof name === 'string' && name.trim()) {
                    typed[id] = name.trim()
                }
            }
            // The signaling server says who each session is: an account id and
            // the account's name for a signed-in person, no account id for a
            // guest. It forgets a session that leaves, so this is noted while
            // the session is here.
            const identify = (id) => {
                if (known[id] && known[id].account) {
                    return
                }
                const talk = window.OCA && window.OCA.Talk && window.OCA.Talk.SimpleWebRTC
                const joined = talk && talk.connection && talk.connection.joinedUsers
                const entry = joined && joined[id]
                if (entry) {
                    const name = (entry.user && entry.user.displayname) || ''
                    known[id] = { account: name ? entry.userid || '' : '', guest: !entry.userid, name }
                }
            }
            const person = (id) => {
                const who = known[id] || {}
                return {
                    key: who.account ? 'account ' + who.account : 'session ' + id,
                    kind: who.account ? 'member' : who.guest ? 'guest' : 'unverified',
                    name: who.account ? who.name : typed[id] || who.name,
                }
            }
            const note = (id, flag) => {
                if (!!state[id] === !!flag) {
                    return
                }
                if (flag) {
                    identify(id)
                    const { key, kind } = person(id)
                    if (heard.length >= MAX_CHANGES || (starts[key] || 0) >= MAX_EACH
                            || (kind !== 'member' && others >= MAX_OTHERS)) {
                        return
                    }
                    starts[key] = (starts[key] || 0) + 1
                    others += kind === 'member' ? 0 : 1
                }
                // a "stopped" is always kept, so nobody is left speaking to the end
                state[id] = flag
                heard.push([Date.now(), id, flag])
            }
            // A name as the transcript step will read it, so that two it would
            // take for one are told apart here.
            const clean = (name) => Array.from(String(name || ''))
                .filter((c) => c.length > 1 || c < '\ud800' || c > '\udfff')
                .join('').replace(/[\x00-\x1f\x7f\x85:\s]+/g, ' ').trim()
            const cut = (name, length) => Array.from(name).slice(0, length).join('').trim()
            // One label for each person. Whoever is not signed in is marked, so
            // a typed name never reads as a member's.
            const labeller = () => {
                const taken = new Set()
                const given = Object.create(null)
                return ({ key, kind, name }) => {
                    for (let n = 1; !given[key]; n++) {
                        const mark = kind === 'member'
                            ? (n > 1 ? ` (${n})` : '')
                            : ` (${kind}${n > 1 ? ' ' + n : ''})`
                        const label = cut(clean(name), MAX_NAME - mark.length) + mark
                        if (!taken.has(label)) {
                            taken.add(label)
                            given[key] = label
                        }
                    }
                    return given[key]
                }
            }
            // The tile shows a name only. It goes to a person when exactly one
            // goes by it, and is otherwise marked unverified.
            const tileLog = () => {
                const label = labeller()
                const short = (name) => cut(clean(name), MAX_NAME)
                const sessions = Array.from(new Set(Object.keys(typed).concat(Object.keys(known))))
                const found = Object.create(null)    // tile name -> label
                return tile.map(([ms, shown, flag]) => {
                    if (!found[shown]) {
                        const people = new Map()
                        sessions.forEach((id) => {
                            const one = person(id)
                            if (short(typed[id]) === shown || short(one.name) === shown) {
                                people.set(one.key, one)
                            }
                        })
                        found[shown] = label(people.size === 1
                            ? people.values().next().value
                            : { key: 'tile ' + shown, kind: 'unverified', name: shown })
                    }
                    return [ms, found[shown], flag]
                })
            }
            const hook = (rtc) => {
                rtc.on('nick', (data) => data && remember(data.id, data.name))
                rtc.on('channelMessage', (peer, label, data) => {
                    const type = data && data.type
                    if (!peer || (type !== 'speaking' && type !== 'stoppedSpeaking')) {
                        return
                    }
                    remember(peer.id, peer.nick)
                    diag.events++
                    note(peer.id, type === 'speaking' ? 1 : 0)
                })
                diag.hooked = 1
            }
            const sample = () => {
                try {
                    const rtc = window.OCA && window.OCA.Talk && window.OCA.Talk.SimpleWebRTC
                    if (rtc && !diag.hooked) {
                        hook(rtc)
                    }
                    const peers = (rtc && rtc.webrtc && rtc.webrtc.peers) || []
                    const here = new Set()
                    peers.forEach((peer) => {
                        here.add(peer.id)
                        remember(peer.id, peer.nick)
                        identify(peer.id)
                    })
                    diag.peers = Math.max(diag.peers, here.size)
                    // someone who leaves while speaking never sends "stopped"
                    for (const id in state) {
                        if (state[id] && peers.length && !here.has(id)) {
                            note(id, 0)
                        }
                    }
                    const nameEl = document.querySelector('.video-container-big .participant-name')
                    const name = cut(clean(nameEl && nameEl.textContent), MAX_NAME)
                    if (name !== big) {
                        const now = Date.now()
                        if (bigKept) {
                            tile.push([now, big, 0])
                        }
                        bigKept = !!name && tile.length < MAX_CHANGES && (tiled[name] || 0) < MAX_EACH
                        if (bigKept) {
                            tiled[name] = (tiled[name] || 0) + 1
                            tile.push([now, name, 1])
                        }
                        big = name
                    }
                } catch (e) {
                    diag.error = String(e)
                }
            }
            window.__speakRead = () => {
                const label = labeller()
                // by person, not session: one account on two devices counts once
                const active = Object.create(null)
                const log = []
                diag.unnamed = 0
                heard.forEach(([ms, id, flag]) => {
                    const one = person(id)
                    if (!clean(one.name)) {
                        diag.unnamed++
                        return
                    }
                    const name = label(one)
                    const ids = active[one.key] || (active[one.key] = new Set())
                    const before = ids.size
                    if (flag) {
                        ids.add(id)
                    } else {
                        ids.delete(id)
                    }
                    if (!before !== !ids.size) {
                        log.push([ms, name, ids.size ? 1 : 0])
                    }
                })
                diag.from = log.length ? 'channel' : 'tile'
                return { log: log.length ? log : tileLog(), diag }
            }
            window.__speakWatch = setInterval(sample, 250)
            sample()
        }
    '''

    def startSpeakingWatch(self):
        self.speakingLogJson = None

        try:
            self.seleniumHelper.execute(self.SPEAKING_WATCH_JS)
        except Exception:
            self.logger.exception("Could not start the speaking watch; recording goes on without names")

    def disconnect(self):
        """
        Disconnects from the signaling server.
        """

        try:
            self.speakingLogJson = self.seleniumHelper.execute('''
                clearInterval(window.__speakWatch)
                return JSON.stringify(window.__speakRead ? window.__speakRead() : { log: [], diag: null })
            ''')
        except Exception:
            self.logger.exception("Could not read the speaking watch")

        self.seleniumHelper.execute('''
            OCA.Talk.signalingKill()
        ''')
