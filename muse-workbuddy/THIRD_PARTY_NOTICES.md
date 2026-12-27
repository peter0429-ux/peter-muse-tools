# Third-party notices and research notes

`muse-workbuddy` is an independent community project. It is not affiliated with,
endorsed by, or sponsored by Tencent, WorkBuddy, or Meta. "WorkBuddy", "CodeBuddy"
and "Muse" are trademarks of their respective owners.

## Code adapted from the same workspace

- The subagent task manager, workspace guards, file tools, snapshot helpers and
  process runner are adapted from **muse-agent-bridge** (MIT). They were extended
  for WorkBuddy account selection, model sessions and CLI execution.
- The dual-era MCP transport/config/CLI structure follows **muse-netease** (MIT).

Both projects are part of the same self-hosted Muse tool collection. Their MIT
license permits reuse; this project keeps the same license.

## Protocol research and community references

Endpoints and wire behavior are based on publicly available reverse-engineered
notes and open-source projects, including:

- `@kukonce/dsh-workbuddy` (protocol notes and WorkBuddy adapter)
- `dsh-connect-workbuddy` / `dsh-workbuddy-xdpool` (account pool, check-in and
  WorkBuddy client behavior)
- `lxy579/workbuddy-auto-checkin` and `88lin/workbuddy-auto-signin` (check-in
  endpoint behavior and risk notes)
- `LinHaiJ/workbuddy-mcp` (WorkBuddy Code CLI headless invocation pattern)

No source from these references is copied wholesale; the implementation here is
independent and adapted only for this connector. Check their licenses and
project pages before redistributing their code.

## WorkBuddy terms

WorkBuddy's plugin/account endpoints are unofficial and may change at any time.
Automating a personal account, including check-in, may be restricted by the
service's terms. Use this project only with accounts you own and at your own
risk. Prefer the official WorkBuddy client when that is an option.

## MIT license of adapted projects

The following MIT notices apply to the adapted code described above:

```text
MIT License

Copyright (c) 2026 muse-agent-bridge contributors
Copyright (c) 2026 muse-netease contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
