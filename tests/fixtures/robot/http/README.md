# Saved HTTP responses for the robot

Raw HTTP/1.1 responses (status line, headers, blank line, body) used by
`tests/test_robot_url.py` and `tests/test_robot_fetch.py` (slice 3 of the
INQUIRY robot, `docs/INQUIRY-ROBOT-SLICE3.md`). The fake `fetch` in
`tests/robot_fetch_helpers.py` turns them into `FetchResult`s; one test
serves `zone-forecast.http` unchanged to the real fetcher on 127.0.0.1.
Every file has a correct `Content-Length` and `Connection: close`.

| File | Status | Body | Source |
| --- | --- | --- | --- |
| `zone-forecast.http` | 200, `text/plain` | `tests/fixtures/plaintext/mez023.txt`, byte for byte | NWS zone forecast product for Coastal York, Maine, saved 2026-11-25 (see `docs/TEXT-EXTRACTOR.md`, "Sources"). Public domain US Government work. |
| `page.http` | 200, `text/html; charset=utf-8` | a short page with a title, script, style, navigation, a heading, a paragraph with one non-ASCII letter, a list and a footer | synthetic, written for these tests |
| `hostile.http` | 200, `text/html; charset=utf-8` | a 5,000-character title, CR LF and header-like lines in text, terminal escapes, bidirectional controls, NUL, BEL, DEL, a script | synthetic |
| `not-found.http` | 404, `text/html` | a one-line page | synthetic |
| `unavailable.http` | 503, `Retry-After: 120` | one line | synthetic |
| `busy.http` | 429, `Retry-After` as an HTTP date (`Wed, 25 Nov 2026 05:03:00 GMT`) | one line | synthetic |
| `image.http` | 200, `image/gif` | a 1x1 GIF | synthetic |

No file comes from Winlink or any Winlink service. Hosts in the tests are
`example.org`, `example.com`, `public.example` and the NWS file server
named in the forecast product; no test connects to any of them.
