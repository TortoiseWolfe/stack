// The recorder's speaking watch (SPEAKING_WATCH_JS in recorder/Participant.py),
// run against a stand-in call page. Run: node --test test_speaking_watch.js
const test = require('node:test')
const assert = require('node:assert')
const fs = require('node:fs')
const path = require('node:path')

const py = fs.readFileSync(path.join(__dirname, 'recorder', 'Participant.py'), 'utf8')
const src = py.split(/SPEAKING_WATCH_JS = r?'''/)[1].split("'''")[0]

// The page holds what Talk holds: the peers in the call, and for each session
// what the signaling server said when it joined.
function page () {
    const on = {}
    const joinedUsers = {}
    const rtc = { on: (event, f) => { on[event] = f }, webrtc: { peers: [] }, connection: { joinedUsers } }
    const win = { OCA: { Talk: { SimpleWebRTC: rtc } } }
    let big = ''
    let tick
    new Function('window', 'document', 'setInterval', src)(
        win, { querySelector: () => ({ textContent: big }) }, (f) => { tick = f; return 1 })

    const add = (peer, entry) => {
        if (entry) {
            joinedUsers[peer.id] = { sessionid: peer.id, ...entry }
        }
        rtc.webrtc.peers.push(peer)
        tick()
        return peer
    }
    return {
        // signed in: the server sends the account id and the account's name
        member: (id, userid, name, typed = name) => add({ id, nick: typed }, { userid, user: { displayname: name } }),
        // a guest: no account id, and the name is whatever they typed
        guest: (id, typed) => add({ id, nick: typed }, { userid: '' }),
        // a session the server said nothing about
        stranger: (id, typed) => add({ id, nick: typed }),
        leave: (peer) => {
            delete joinedUsers[peer.id]
            rtc.webrtc.peers = rtc.webrtc.peers.filter((p) => p !== peer)
            tick()
        },
        talk: (peer) => {
            on.channelMessage(peer, 'status', { type: 'speaking' })
            on.channelMessage(peer, 'status', { type: 'stoppedSpeaking' })
        },
        tile: (name) => { big = name; tick() },
        read: () => win.__speakRead().log,
    }
}

const who = (log) => [...new Set(log.map((e) => e[1]))]

test('a guest who types a member\'s name is shown as a guest', () => {
    const p = page()
    p.member('s1', 'm1', 'Member One')
    const guest = p.guest('s2', 'Member One')
    p.talk(guest)
    assert.deepStrictEqual(who(p.read()), ['Member One (guest)'])
})

test('a signed-in person\'s name comes from Talk, not from what their browser says', () => {
    const p = page()
    p.talk(p.member('s1', 'm1', 'Member One', 'Somebody Else'))
    assert.deepStrictEqual(who(p.read()), ['Member One'])
})

test('two accounts with one display name stay two people', () => {
    const p = page()
    p.talk(p.member('s1', 'm1', 'Sam'))
    p.talk(p.member('s2', 'm2', 'Sam'))
    assert.deepStrictEqual(who(p.read()), ['Sam', 'Sam (2)'])
})

test('two guests with one name stay two people', () => {
    const p = page()
    p.talk(p.guest('s1', 'Sam'))
    p.talk(p.guest('s2', 'Sam'))
    assert.deepStrictEqual(who(p.read()), ['Sam (guest)', 'Sam (guest 2)'])
})

test('one account on two devices is one person', () => {
    const p = page()
    const laptop = p.member('s1', 'm1', 'Sam')
    const phone = p.member('s2', 'm1', 'Sam')
    p.talk(laptop)
    p.talk(phone)
    assert.deepStrictEqual(who(p.read()), ['Sam'])
})

test('a person who left before the recording stopped keeps their name', () => {
    const p = page()
    const member = p.member('s1', 'm1', 'Member One', 'typed')
    const guest = p.guest('s2', 'Member One')
    p.talk(member)
    p.talk(guest)
    p.leave(member)
    p.leave(guest)
    assert.deepStrictEqual(who(p.read()), ['Member One', 'Member One (guest)'])
})

test('a session the server said nothing about is not shown as a member or a guest', () => {
    const p = page()
    p.talk(p.stranger('s1', 'Member One'))
    assert.deepStrictEqual(who(p.read()), ['Member One (unverified)'])
})

test('names are cut to 60 characters and the guest mark survives the cut', () => {
    const p = page()
    p.talk(p.guest('s1', 'x'.repeat(2000)))
    p.talk(p.member('s2', 'm1', '\u{1F600}'.repeat(100)))
    const [guest, member] = who(p.read())
    assert.strictEqual(guest, 'x'.repeat(52) + ' (guest)')
    assert.strictEqual(member, '\u{1F600}'.repeat(60))
})

test('names the next step would read as one are told apart here', () => {
    // the transcript step turns ':' into a space and cuts at 60
    const p = page()
    p.talk(p.member('s1', 'm1', 'A:B'))
    p.talk(p.member('s2', 'm2', 'A B'))
    p.talk(p.member('s3', 'm3', 'y'.repeat(60) + 'one'))
    p.talk(p.member('s4', 'm4', 'y'.repeat(60) + 'two'))
    const names = who(p.read())
    assert.strictEqual(names.length, 4)
    assert.ok(names.every((n) => Array.from(n).length <= 60 && !n.includes(':')))
})

test('half a character in a typed name cannot spoil the log', () => {
    const p = page()
    p.talk(p.guest('s1', 'Sam\uD800'))
    assert.deepStrictEqual(who(p.read()), ['Sam (guest)'])
})

test('one person cannot use up the whole speaking log', () => {
    const p = page()
    const noisy = p.member('s1', 'm1', 'Noisy')
    for (let i = 0; i < 30000; i++) {
        p.talk(noisy)
    }
    p.talk(p.member('s2', 'm2', 'Other'))
    assert.deepStrictEqual(who(p.read()), ['Noisy', 'Other'])
})

test('guests who keep rejoining cannot use up the members\' room in the log', () => {
    const p = page()
    for (let session = 0; session < 10; session++) {
        const guest = p.guest('g' + session, 'Noisy')
        for (let i = 0; i < 4000; i++) {
            p.talk(guest)
        }
        p.leave(guest)
    }
    p.talk(p.member('s1', 'm1', 'Member One'))
    assert.ok(who(p.read()).includes('Member One'))
})

test('a stop is kept for every start when the log fills', () => {
    const p = page()
    const noisy = p.member('s1', 'm1', 'Noisy')
    for (let i = 0; i < 30000; i++) {
        p.talk(noisy)
    }
    const log = p.read()
    assert.strictEqual(log.filter((e) => e[2] === 1).length, log.filter((e) => e[2] === 0).length)
})

test('the large tile marks a guest the same way', () => {
    const p = page()
    p.guest('s1', 'Sam')
    p.tile('Sam')
    p.tile('')
    assert.deepStrictEqual(who(p.read()), ['Sam (guest)'])
})

test('a tile name that two people share is not given to either', () => {
    const p = page()
    p.member('s1', 'm1', 'Sam')
    p.guest('s2', 'Sam')
    p.tile('Sam')
    assert.deepStrictEqual(who(p.read()), ['Sam (unverified)'])
})

test('the large tile list is limited too', () => {
    const p = page()
    for (let i = 0; i < 60000; i++) {
        p.tile('n' + (i % 2))
    }
    p.tile('Other')
    const log = p.read()
    assert.ok(log.length <= 40002, `kept ${log.length}`)
    assert.ok(who(log).some((n) => n.startsWith('Other')))
})
