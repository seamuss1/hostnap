# Monitoring and alerts

A sleeping host looks like a dead one to every monitor. This page shows how hostnap reaches you when
something is wrong, and how your monitor learns that a silence is planned.

## Alerts

hostnap sends a message only when a person has to know something, and one more when it is over. It does
not write to you because the host went to sleep.

There are two ways, and you can use both.

A webhook gets the alert as JSON by POST. The address is a secret, so it stands in a file. It must
begin with `https://`.

```toml
[notify]
webhook_url_file = "/etc/hostnap/webhook-url"
```

A program of your own gets the same JSON on its standard input. Use it if your service expects
another form, or if it speaks only plain HTTP:

```toml
[notify]
command = ["/usr/local/lib/hostnap/notify"]
```

This one passes the text to a [ntfy](https://ntfy.sh) server. Save it as
`/usr/local/lib/hostnap/notify` and make it executable:

```python
#!/usr/bin/python3
import json
import sys
import urllib.request

alert = json.load(sys.stdin)
request = urllib.request.Request('https://ntfy.example.org/my-server', alert['text'].encode(),
                                 {'Title': alert['subject']})
urllib.request.urlopen(request, timeout=15)
```

Then restart hostnapd and try it:

```console
$ hostnap notify test
A test message was sent. Look whether it has arrived.
```

This is what an alert looks like:

```json
{
  "subject": "titan: not every backup was made",
  "host": "titan",
  "kind": "alert",
  "cause": "window-partial",
  "key": "window-partial",
  "at": 1772594013.8,
  "seq": 1772434800054,
  "text": "The backup window \"nightly\" of 2026-03-04 has ended with 3 of 4 backups made. Not made: the backup of guest 4001 (\"guests\") (failed).",
  "detail": {
    "date": "2026-03-04",
    "result": "partial",
    "window": "nightly"
  }
}
```

`kind` is `alert`, `clear` when it is over, or `test`. A test has only `subject`, `text`, `host`, `kind`
and `cause`. If a message cannot be sent, hostnap tries again until it can. After a crash a message can
come twice, and none is lost.

### All alerts

`subject` is the name of the host and the words in the second column.

| `cause` | Subject | What it means |
| --- | --- | --- |
| `drain-failed` | could not go to sleep | A guest did not shut down, or something broke meanwhile. |
| `power-off-slow` | hangs while shutting down | The host was told to shut down and is still on. |
| `sleep-limit` | has slept too often today | It stays on until the first of these sleeps is a day old. |
| `wake-failed` | did not wake up | It was asked to start and did not get ready in time. |
| `not-joined` | is on but not in its cluster | It answers, but the cluster does not see it. |
| `cluster-short` | its cluster has lost its quorum | The host is asleep, and its vote would not bring the quorum back, so waking it would not help. The text names the members that are offline. hostnap never changes the votes. |
| `guest-start-failed` | came back without a guest | A guest that ran before the sleep does not run again. hostnap tries three times, and for six hours while Proxmox holds the guest locked, for a backup for example. |
| `guest-stop-failed` | a guest still runs after its claim | A claim on a graphics card had started it, and it does not go down after the claim; or an on-demand guest that fell idle was asked to shut down, and it does not go. hostnap tries again for a day, then leaves it to you. |
| `awake-long` | is on without being used | Something other than use has kept it on for 4 hours. |
| `hold-long` | has been kept on for long | A lease or claim alone has kept it on for 12 hours. |
| `hook-failed` | a program of yours failed | Your hook ended badly; the text says which one and at which moment. |
| `fault-tolerated` | something is broken | It has lasted for an hour and no longer keeps the host on. |
| `power-unknown` | on or off is not known | hostnap switches nothing off meanwhile. |
| `unexpected-off` | switched off unexpectedly | hostnap found that a host it was managing went off without its shutdown request. |
| `tick-failed` | hostnap itself has a problem | Please report it if it comes back. |
| `drill-failed` | the drill failed | The text says at which step. |
| `wake-budget` | was woken too often today | Automatic wakes are used up; people can still wake it. |
| `pause-reminder` | sleeping is still paused | Once a day while there is a pause without an end. |
| `window-partial` | not every backup was made | The text names what is missing. |
| `window-failed` | no backup was made | |
| `window-abandoned` | a backup window was given up | Its time was over before all jobs had ended. |
| `window-missed` | a backup window did not open | For example because the controller was off. |
| `job-lost` | lost sight of a backup | hostnap no longer knows whether it runs, and lets the host go to sleep: [what to do](backups.md#if-a-target-falls-silent). |
| `front-disabled` | a wake front is out of service | The alert says why, for example that another program uses its port. |
| `answer-failed` | cannot answer for its addresses | The answerer broke, for example because its claim interface is gone. It gives every claimed address back, and hostnapd starts fresh and takes them again. |
| `schedule-missed` | missed a scheduled wake | |
| `clock-waits` | set times wait for the clock | The clock of the controller has not been synchronised for an hour. Scheduled wakes and backup windows wait until it is. |
| `store-replaced` | hostnap lost its records | The database was damaged. The old file is kept, and hostnap only watches again. |
| `store-unwritable` | hostnap cannot write to its disk | It switches nothing off until it can. |

## Who watches hostnap?

A dead program cannot send an alert. So let your monitor look at hostnap itself. There are three ways:

| Way | Needs | Tells |
| --- | --- | --- |
| `/run/hostnap/hostnap.prom` on the controller | nothing | four numbers, for the textfile collector of node_exporter |
| `GET /healthz` | [the HTTP interface](api.md) | 200 while hostnap works, 503 if it hangs |
| `GET /metrics` | the same, and [a token](api.md#get-metrics) with the right `read` once one is set | everything below, for Prometheus |

The service also reports to systemd, which starts it again if it hangs.

## Tell your monitor that the silence is planned

`hostnap_asleep_on_purpose` is 1 while the host sleeps because hostnap wanted it to. Believe it only
while hostnap is alive and can look. It is 0 when the latest check fails. The time stamp of the last
successful check must also be fresh. As a rule for Prometheus:

```yaml
groups:
  - name: titan
    rules:
      - alert: TitanIsDown
        expr: |
          up{job="titan"} == 0
          unless on() (
            hostnap_asleep_on_purpose == 1
            and time() - hostnap_last_tick_timestamp_seconds < 180
            and hostnap_last_tick_timestamp_seconds <= time()
          )
        for: 15m
        annotations:
          summary: titan does not answer, and hostnap did not put it to sleep
      - alert: HostnapIsDead
        expr: time() - hostnap_last_tick_timestamp_seconds > 600 or absent(hostnap_last_tick_timestamp_seconds)
        for: 5m
        annotations:
          summary: hostnap has not looked at the host for 10 minutes, so nobody would wake it
```

The 15 minutes leave time for going to sleep and waking up.

For Prometheus to read the metrics, open the HTTP interface and make a token with the right `read`
([how](api.md#tokens)):

```yaml
scrape_configs:
  - job_name: hostnap
    static_configs:
      - targets: ['192.0.2.5:8420']
    authorization:
      credentials_file: /etc/prometheus/hostnap-token
```

Other monitors: let them ask `GET /v1/status` and look at the fields `phase`, `cause` and `looked_at`. The
status page at `http://192.0.2.5:8420/` shows the same for people. A browser asks for a login there:
the token is the password, and the name does not matter.

## All metrics

The first four are also in the file.

| Metric | Meaning |
| --- | --- |
| `hostnap_last_tick_timestamp_seconds` | when hostnap last looked at the host with success; 0 before the first time |
| `hostnap_asleep_on_purpose` | 1 while the host sleeps because hostnap wanted it to |
| `hostnap_open_alerts` | troubles that were reported and are not over |
| `hostnap_next_wake_timestamp_seconds` | the next planned wake; missing if there is none |
| `hostnap_build_info` | always 1; the version is in the label |
| `hostnap_ticking` | 1 while hostnap works |
| `hostnap_look_failed` | 1 if the last look at the host failed; the rest is then from the last look that worked |
| `hostnap_phase` | 1 for the present phase: `awake`, `draining`, `powering_off`, `asleep`, `waking`, `restoring`, `unknown` |
| `hostnap_mode` | 1 for the present mode: `observe` or `armed` |
| `hostnap_power_state` | 1 for the present state: `on`, `off` or `unknown` |
| `hostnap_power_watts` | what the host draws, if something measures it |
| `hostnap_idle_seconds` | how long nobody has used the host |
| `hostnap_idle_needed_seconds` | how long that must be before it sleeps |
| `hostnap_blockers` | reasons that keep the host on, by `kind`: `in_use`, `unsafe`, `job`, `fault` |
| `hostnap_faults_passed_over` | things that are broken and no longer keep the host on |
| `hostnap_sleeps_last_day` | sleeps within 24 hours |
| `hostnap_last_asleep_timestamp_seconds` | when it last fell asleep |
| `hostnap_last_awake_timestamp_seconds` | when it last came up |
| `hostnap_leases` | leases that keep it on |
| `hostnap_paused` | 1 while there is a pause |
| `hostnap_claims` | claims of graphics cards, by `state` |
| `hostnap_backup_windows_open` | open backup windows |
| `hostnap_backup_last_success_timestamp_seconds` | when a job last succeeded completely, by `window` and `job`; 0 if not known |
| `hostnap_front_up` | 1 while a wake front listens |
| `hostnap_api_refused_connections` | connections to the API turned away since hostnapd started, because too many were open |

To notice that backups have stopped, use
`time() - hostnap_backup_last_success_timestamp_seconds > 2 * 86400`.
