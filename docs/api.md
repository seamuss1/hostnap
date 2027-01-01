# HTTP interface

Everything that the `hostnap` command can do with the service, a program can do too. It is plain HTTP
with JSON. There are two doors:

- The socket `/run/hostnap/api.sock` on the controller, always there. Whoever may open it, root and
  the group `hostnap`, may do everything. No token is needed.
- An address in the network, off until you switch it on. Each program needs a token there.

## Switch it on

```toml
[api]
listen = "192.0.2.5:8420"

[[api.token]]
name = "dashboard"
sha256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
rights = ["read"]
```

`listen` names one address of the controller. It is not encrypted. On a network that you do not trust,
put a proxy with HTTPS in front of it.

### Behind a proxy

Set at least one token, also if `listen` is a loopback address such as `127.0.0.1:8420`. As soon as
there is one, everybody needs one. As long as there is none, every program on the controller may read the
status page and the metrics, and a proxy on the controller is such a program: everybody who reaches it
would see who uses the host and why.

A proxy can also say itself that it asks for somebody else, by one of the headers `Forwarded`, `Via`,
`X-Real-IP` or `X-Forwarded-...`. hostnap then never answers without a token. Many proxies do so. nginx
does not, so add the second line:

```text
proxy_pass http://127.0.0.1:8420;
proxy_set_header X-Forwarded-For $remote_addr;
```

Try it from another machine, without a token. The answer must be 401:

```sh
curl -i https://hostnap.example.org/metrics
```

### Tokens

A token is a password for a program. Make one, give it to the program, and put only its hash into the
configuration:

```sh
openssl rand -hex 32
printf %s "THE-TOKEN" | sha256sum
```

| Right | Allows |
| --- | --- |
| `read` | look at everything except ids of leases and claims |
| `wake` | wake the host |
| `lease` | keep it on |
| `claim` | claim graphics cards |
| `operate` | sleep, pause, drill, arm, disarm, run backups, test alerts |

A program sends the token in a header:

```sh
curl -H "Authorization: Bearer $TOKEN" http://192.0.2.5:8420/v1/status
```

Over the socket, without a token:

```sh
curl --unix-socket /run/hostnap/api.sock http://localhost/v1/status
```

The `hostnap` command can use the address as well, from any machine:

```sh
hostnap --server http://192.0.2.5:8420 --token-file /etc/hostnap-token status
```

## Rules

- A time is in Unix seconds, a duration in seconds. Names of durations end in `_s`. In the examples
  below, times are rounded.
- An answer gets new fields without notice. Pass over what you do not know.
- `POST` takes a JSON object. An unknown field is an error, so that a misspelt one is noticed.
- Everything that changes something goes on in the background. You get an answer at once and look later
  how it went.
- A browser may not send requests from another site's page. Requests with an `Origin` header are
  refused, unless they only read.
- On a loopback address, `Host` must be `localhost` or the address itself.

### Errors

```json
{
  "error": {
    "code": "refused",
    "message": "This is not the host's name, so nothing was done.",
    "hint": "Type the name of the host as \"hostnap status\" shows it."
  }
}
```

| Status | Meaning |
| --- | --- |
| 400 | the request is wrong; the message says what |
| 401 | no token, or an unknown one |
| 403 | the token lacks the right |
| 404 | there is no such address, demand or claim |
| 409 | understood and refused; the message says why |
| 413 | the request is too large |
| 503 | hostnap cannot do it at the moment. With the code `busy` nothing was done, and you may ask again. |

`message` and `hint` are for people, and their wording changes. `code` is for programs.

## Looking

### `GET /v1/status`

Right: `read`. The whole state. `headline` is a sentence that you can show as it is.

```json answer
{
  "api": 1,
  "version": "0.1.0",
  "now": 1772437286.5,
  "at": 1772437229,
  "looked_at": 1772437229,
  "ticking": true,
  "host": "titan",
  "headline": "titan is on, because it is in use. media (4001) is in use: it transfers 215 KiB/s, and its limit is 64 KiB/s.",
  "mode": "armed",
  "phase": "awake",
  "step": "titan is on.",
  "cause": "drill",
  "since": 1772435092.5,
  "deadline": null,
  "busy": false,
  "ready": true,
  "power": {
    "state": "on",
    "text": "The host is on: its Proxmox API answers.",
    "reason": "api",
    "watts": 98,
    "proven": ["bmc", "meter"],
    "sources": [
      {
        "source": "bmc",
        "state": "on",
        "at": 1772437228.8,
        "reason": "",
        "watts": null,
        "changing": false
      },
      {
        "source": "meter",
        "state": "on",
        "at": 1772437229,
        "reason": "",
        "watts": 98,
        "changing": false
      },
      {
        "source": "network",
        "state": "on",
        "at": 1772437229,
        "reason": "ping_answered",
        "watts": null,
        "changing": false
      }
    ]
  },
  "idle": {"for_s": null, "needed_s": 1800, "sleeps_at": null},
  "reasons": [
    {
      "kind": "in_use",
      "key": "traffic:4001",
      "text": "media (4001) is in use: it transfers 215 KiB/s, and its limit is 64 KiB/s.",
      "since": 1772437047.5,
      "until": null,
      "counts": true,
      "settling": false,
      "detail": {"rate": 220000, "limit": 65536, "suggested_limit": null}
    }
  ],
  "next_wake": {"at": 1772505000, "source": "backup:nightly"},
  "guests": [
    {"vmid": 4001, "name": "media", "role": "service", "status": "running"},
    {"vmid": 4002, "name": "desktop", "role": "on_demand", "status": "stopped"},
    {"vmid": 4101, "name": "nas", "role": "service", "status": "running"}
  ],
  "idle_guests": [],
  "demands": [],
  "leases": [],
  "claims": [],
  "backup": {
    "open": [],
    "next_opening": 1772505000,
    "last_good": [
      {"window": "nightly", "job": "photos", "at": null},
      {"window": "nightly", "job": "database", "at": null},
      {"window": "nightly", "job": "guests", "at": null}
    ]
  },
  "fronts": [],
  "answer": [],
  "alerts": [],
  "virtual_sleep": null,
  "last_failure": "",
  "last_asleep": 1772434937.3,
  "last_awake": 1772435092.5,
  "sleeps_today": 1,
  "sleep_request": null,
  "drill": {
    "state": "passed",
    "at": 1772434860,
    "who": "root",
    "round": 1,
    "rounds": 1,
    "note": "",
    "off_s": 76.8,
    "ready_s": 86.6,
    "counts": true
  },
  "problem": "",
  "failing": false,
  "refused_connections": 0
}
```

The fields that are asked for most:

| Field | Meaning |
| --- | --- |
| `mode` | `observe` or `armed` |
| `phase` | `awake`, `draining` (guests shut down), `powering_off`, `asleep`, `waking`, `restoring` (guests start again after a sleep that was given up), `unknown` |
| `ready` | the host is on and can be used |
| `reasons` | why it is on. `kind` is `in_use`, `unsafe`, `job` or `fault`. `counts` is false for a fault that no longer keeps it on. |
| `idle.sleeps_at` | when it goes to sleep if nothing changes; empty if that cannot be said |
| `next_wake` | the next planned wake |
| `alerts` | trouble that is not over |
| `virtual_sleep` | while hostnap only watches: since when the host would have been asleep |
| `at`, `looked_at` | when hostnap last tried to look at the host, and when it last could. `looked_at` is null if it never could since its start. |
| `ticking`, `failing` | `ticking` false: hostnap hangs. `failing` true: the last look failed. In both cases the rest is from `looked_at`. |

### `GET /v1/events`

Right: `read`. What has happened, oldest first. Without `after` you get the latest ones. To follow, ask
again with `after` set to `next`. `more` says that there is more already. `limit` is up to 500, and
`cause` picks one kind: `GET /v1/events?after=1772434800026&limit=100&cause=wake-started`.

```json answer
{
  "events": [
    {
      "seq": 1772434800015,
      "at": 1772436986.5,
      "cause": "armed",
      "severity": "notice",
      "text": "root armed hostnap: from now on it puts titan to sleep.",
      "detail": {}
    },
    {
      "seq": 1772434800016,
      "at": 1772436987,
      "cause": "would-wake",
      "severity": "info",
      "text": "titan would have slept for 30 seconds until now. Now hostnap is armed.",
      "detail": {"early": false, "slept_s": 30}
    }
  ],
  "next": 1772434800016,
  "more": false
}
```

### `GET /v1/report`

Right: `read`. How the time was used, for example `GET /v1/report?days=7`, at most 90 days. The key `""`
in `awake_for_s` stands for time in which nobody used the host. `days` holds one row per local day of
the controller's zone: hours off, on and unlogged, and the reasons of the on time. Unlogged is the
time in which hostnap did not run, or did not know whether the host was on; it counts as neither on
nor off. Only one report at a time is made for
each program; otherwise the answer is 503 `busy`.

```json answer
{
  "since": 1772350886.5,
  "until": 1772437286.5,
  "phases_s": {
    "unknown": 5.5,
    "awake": 2184,
    "draining": 34.5,
    "powering_off": 46.3,
    "asleep": 68.6,
    "waking": 86.6,
    "virtual-sleep": 60.5
  },
  "awake_for_s": {"traffic-settling:4101": 114.5, "": 1830.5, "traffic:4001": 239},
  "sleeps": 1,
  "would_sleeps": 1,
  "used_early": 1,
  "traffic": [
    {
      "vmid": 4001,
      "name": "media",
      "limit": 65536,
      "rate": 220000,
      "quietest": 1000,
      "suggested": null
    },
    {
      "vmid": 4101,
      "name": "nas",
      "limit": 65536,
      "rate": 1000,
      "quietest": 1000,
      "suggested": null
    }
  ],
  "days": [
    {
      "day": "2026-03-01",
      "off_s": 0.0,
      "on_s": 0.0,
      "unlogged_s": 58713.5,
      "reasons": {}
    },
    {
      "day": "2026-03-02",
      "off_s": 420.0,
      "on_s": 2066.5,
      "unlogged_s": 25200.0,
      "reasons": {"demand": 180.0, "traffic:4001": 1886.5}
    }
  ]
}
```

### `GET /v1/config`

Right: `read`. Every setting with its value and where it comes from. Secrets are not in it. This is one
of the entries:

```json answer
{
  "source": "/etc/hostnap/hostnap.toml",
  "settings": [
    {
      "path": "host.sleep.idle",
      "value": "30m",
      "unit": "duration",
      "origin": "file",
      "doc": "how long the host must be unused"
    }
  ]
}
```

### `GET /healthz`

No token is needed. 200 while hostnap works, 503 if it hangs. It says nothing about the host.

```json answer
{"ok": true}
```

### `GET /metrics`

Right: `read`. The state for Prometheus, as text: [All metrics](monitoring.md#all-metrics).

As long as the configuration has no `[[api.token]]` at all, a program on the controller needs no token if it
asks at a loopback address, so only if `listen` is one, such as `127.0.0.1:8420`. With the first token
that ends, and everybody needs one.

### `GET /`

Right: `read`. The status page for people. A browser asks for a login: the token is the password, and the
name does not matter. For who needs none, see [`GET /metrics`](#get-metrics).

## Waking and sleeping

### `POST /v1/wake`

Right: `wake`. Asks for the host. It does no harm if the host is on. The host then stays on for 15 minutes
(`linger` in `[host.wake]`). If you need it for longer, take a [lease](#leases) once it is
ready.

```json request
{"reason": "nightly import"}
```

`for_s` says how long to wait for the host at most. `person` is only for a person who asks at this
moment: the pause after a failed wake is skipped then. A program that repeats its request must not say
so.

```json answer
{
  "demand": {
    "id": "d-06c46e235a86ce085bb238b5",
    "source": "cli:root",
    "reason": "nightly import",
    "created": 1772437286.5,
    "expires": 1772441786.5
  },
  "state": "waiting",
  "note": "",
  "joined": false
}
```

### `GET /v1/demands/<id>`

Right: `wake`. How the wake went. `state` is `waiting`, `met` (the host is ready), `expired` or
`withdrawn`. While an attempt has failed, `note` says why.

```json answer
{
  "demand": {
    "id": "d-06c46e235a86ce085bb238b5",
    "source": "cli:root",
    "reason": "nightly import",
    "created": 1772437286.5,
    "expires": 1772441786.5
  },
  "state": "waiting",
  "note": "",
  "joined": false
}
```

### `POST /v1/sleep`

Right: `operate`. Lets the host sleep without waiting for the idle time, if nothing else keeps it on.
Refused while hostnap only watches. Follow it in `sleep_request` of the status.

```json answer
{"state": "waiting", "at": 1772438786.5, "who": "root", "note": ""}
```

### `POST /v1/pause`

Right: `operate`. Keeps the host on, 2 hours if you do not say `for_s`, or without an end with
`"until_resumed": true`. It does not wake it: then `too_late` is true.

```json request
{"reason": "new disk", "for_s": 10800}
```

```json answer
{
  "lease": {
    "id": "p-93ee07a423e9c8b1dccc7fc3",
    "owner": "root",
    "reason": "new disk",
    "created": 1772437586.5,
    "expires": 1772448386.5,
    "kind": "pause"
  },
  "too_late": false
}
```

### `POST /v1/resume`

Right: `operate`. Ends the pause.

```json answer
{"resumed": true}
```

### `POST /v1/drill`

Right: `operate`. Switches the host off and on once. `confirm` is the name of the host. Follow it in
`drill` of the status.

It is refused if hostnap runs on the host itself, or in one of its guests: nobody would be left to wake
the host. If hostnap cannot tell, it is refused as well, unless you say with `"other_machine": true` that
you are sure. The answer can take some seconds, because hostnap looks at itself and at every guest first.
If you close the connection before that is done, no drill begins.

```json request
{"confirm": "titan"}
```

```json answer
{
  "state": "waiting",
  "at": 1772438786.5,
  "who": "root",
  "round": 1,
  "rounds": 1,
  "note": "",
  "off_s": null,
  "ready_s": null,
  "counts": false
}
```

### `POST /v1/arm`

Right: `operate`. Refused without a passed drill, and like a drill if hostnap may run on the host itself.
A host that is measured to be off is certainly another machine, so arming works while it is asleep. If its
being off is only presumed, wake it first.

```json request
{"confirm": "titan"}
```

```json answer
{"mode": "armed"}
```

### `POST /v1/disarm`

Right: `operate`. From now on hostnap only watches.

```json answer
{"mode": "observe"}
```

## Leases

A lease keeps a host on that is on, from 1 minute to 24 hours. Its id is the key to it.

### `POST /v1/leases`

Right: `lease`. Refused while the host sleeps.

```json request
{"owner": "importer", "reason": "nightly import", "for_s": 7200}
```

```json answer
{
  "id": "l-ee13a01935bd173e94f5fd47",
  "owner": "importer",
  "reason": "nightly import",
  "created": 1772437286.5,
  "expires": 1772444486.5,
  "kind": "lease"
}
```

### `GET /v1/leases`

Right: `read`. All leases, and the pause with `kind` `pause`. A token without the right `lease` does not
get to see the ids.

```json answer
{
  "leases": [
    {
      "id": "l-ee13a01935bd173e94f5fd47",
      "owner": "importer",
      "reason": "nightly import",
      "created": 1772437286.5,
      "expires": 1772444486.5,
      "kind": "lease"
    }
  ]
}
```

### `POST /v1/leases/<id>/renew`

Right: `lease`. It lasts at least `for_s` from now. It never gets shorter.

```json request
{"for_s": 10800}
```

```json answer
{
  "id": "l-ee13a01935bd173e94f5fd47",
  "owner": "importer",
  "reason": "nightly import",
  "created": 1772437286.5,
  "expires": 1772448086.5,
  "kind": "lease"
}
```

### `DELETE /v1/leases/<id>`

Right: `lease`. Gives it back.

```json answer
{
  "id": "l-ee13a01935bd173e94f5fd47",
  "owner": "importer",
  "reason": "nightly import",
  "created": 1772437286.5,
  "expires": 1772448086.5,
  "kind": "lease"
}
```

## Claims

[Sharing graphics cards](gpu-claims.md) explains what claims are.

### `POST /v1/claims`

Right: `claim`. Asks for cards. You get an answer at once. The card comes when it is free.

```json request
{"gpus": ["card0"], "owner": "ann", "reason": "render", "ttl_s": 7200, "op_id": "render-0001"}
```

Choose a new `op_id` for each claim. If the answer gets lost, send the same request again: you get the
same claim and not a second one. Also possible: `wait_s` (how long to wait for the card, 1 hour if you
say nothing), `priority`, `guest` (a guest to start with the card; `gpus` names one or more of its cards,
and other claims for the same guest can have the rest) and `wake` (false: only if the host
is on anyway).

```json answer
{
  "claim": {
    "id": "c-a9cdc37fd2643240f2497a40",
    "gpus": ["card0"],
    "owner": "ann",
    "reason": "render",
    "priority": 0,
    "created": 1772437286.5,
    "expires": 1772440886.5,
    "guest": null,
    "state": "preparing"
  },
  "note": "",
  "left_s": 3600,
  "granted_at": null,
  "given": []
}
```

### `GET /v1/claims/<id>`

Right: `claim`. With `?wait_s=50` the answer comes when the state changes, at the latest after 50
seconds. Ask again until `state` is `granted`. It can also become `failed` or `expired`; `note` says why.

```json answer
{
  "claim": {
    "id": "c-a9cdc37fd2643240f2497a40",
    "gpus": ["card0"],
    "owner": "ann",
    "reason": "render",
    "priority": 0,
    "created": 1772437286.5,
    "expires": 1772444487,
    "guest": null,
    "state": "granted"
  },
  "note": "",
  "left_s": 6900.5,
  "granted_at": 1772437287,
  "given": []
}
```

### `GET /v1/claims`

Right: `read`. All claims that are alive: first those that have their cards, then the queue.

```json answer
{
  "claims": [
    {
      "claim": {
        "id": "c-a9cdc37fd2643240f2497a40",
        "gpus": ["card0"],
        "owner": "ann",
        "reason": "render",
        "priority": 0,
        "created": 1772437286.5,
        "expires": 1772444487,
        "guest": null,
        "state": "granted"
      },
      "note": "",
      "left_s": 6900.5,
      "granted_at": 1772437287,
      "given": []
    }
  ]
}
```

### `POST /v1/claims/<id>/renew`

Right: `claim`. It lasts at least `ttl_s` from now.

```json request
{"ttl_s": 10800}
```

```json answer
{
  "claim": {
    "id": "c-a9cdc37fd2643240f2497a40",
    "gpus": ["card0"],
    "owner": "ann",
    "reason": "render",
    "priority": 0,
    "created": 1772437286.5,
    "expires": 1772448386.5,
    "guest": null,
    "state": "granted"
  },
  "note": "",
  "left_s": 10800,
  "granted_at": 1772437287,
  "given": []
}
```

### `DELETE /v1/claims/<id>`

Right: `claim`. Gives the card back. `given` has one entry for each piece the claim held. For the
`demand` that asked for the host, `state` is `withdrawn` or `ended`. For a `guest:<vmid>` it says
what hostnap does from now on: `starts again` for a guest that gave up a card, once that card is
free; `stops when idle` or `keeps running` for the guest the claim started; `untouched` for a guest
the claim named and did not start. A guest that the claim started `keeps running` while another claim
for it lives. The last of these claims says `stops when idle`, also if an earlier one started the
guest. `unconfirmed` means hostnap cannot say, and the piece is not to be treated as given back. In
every other claim answer `given` is empty.

```json answer
{
  "claim": {
    "id": "c-a9cdc37fd2643240f2497a40",
    "gpus": ["card0"],
    "owner": "ann",
    "reason": "render",
    "priority": 0,
    "created": 1772437286.5,
    "expires": 1772437586.5,
    "guest": null,
    "state": "released"
  },
  "note": "",
  "left_s": 0,
  "granted_at": null,
  "given": [
    {
      "effect": "demand",
      "state": "withdrawn"
    }
  ]
}
```

## Backups and alerts

### `GET /v1/backup/windows`

Right: `read`. The latest windows first, up to `limit`. `result` is `ok`, `partial`, `failed`,
`abandoned` or `missed`, and empty while the window is open. `proof` is `verified`, or `exit-code-only`
if nothing has looked at the backup itself.

```json answer
{
  "windows": [
    {
      "id": "w-53a07ca5a91fa25b",
      "name": "nightly",
      "date": "2026-03-02+1",
      "opened": 1772437586.5,
      "lease_until": 1772441800.1,
      "hard_stop": 1772459186.5,
      "state": "closed",
      "result": "ok",
      "runs": [
        {
          "id": "photos-3ec6ee4333",
          "job": "photos",
          "kind": "command",
          "guest": null,
          "target": "nas",
          "state": "ok",
          "started_at": 1772437587.4,
          "ended_at": 1772438200.1,
          "seen": "tidied",
          "seen_at": 1772438200.1,
          "outcome": "ok",
          "proof": "exit-code-only",
          "note": "",
          "log": "nas:hostnap-photos-3ec6ee4333.service"
        }
      ]
    }
  ]
}
```

### `POST /v1/backup/run`

Right: `operate`. Opens a window now. Without `jobs` all of them run.

```json request
{"window": "nightly", "jobs": ["photos"]}
```

```json answer
{"window_id": "w-53a07ca5a91fa25b"}
```

### `POST /v1/notify/test`

Right: `operate`. Sends a test message. The answer comes when it has been sent.

```json answer
{"sent": true}
```
