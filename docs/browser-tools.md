# Browser tools

What an agent can do in agentd's browser (`agentd/devices/browser.py`), and
the Python API for an app that hands a step to a person. The security model is
in [browser-logins.md](browser-logins.md): the lease, the per-site gate, the
policy proxy, credential fills. Nothing here goes around it. Every click,
key, history step, upload, download and human input causes requests that
pass through `Fetch` interception, the site gate and the policy proxy, like
`browser_open`.

## The rules the tools keep

- **Real input only.** Clicks, hovers, drags, wheel scrolling and keys are
  `Input.dispatch*` events, with small jitter and human timing for the agent
  and none for a person. The one synthetic event is `browser_select` on a
  native `<select>`, because macOS draws its popup outside the page.
- **Reads the page can't see.** There is no `Runtime.enable`. Page reads run
  in the `agentd` isolated world of their frame, or through the
  `Accessibility`, `DOMSnapshot`, `DOM` and `Page` domains.
- **Credentials stay out of view.** Every result is scrubbed of known secrets,
  a password field's value is never read, and only `browser_fill_login` types
  credentials.
- **No emulation.** The window keeps its real size and pixel ratio.

## Reading

- **`browser_snapshot(ref=None, max_chars=20000, interactive_only=True)`**
  returns the URL, the title, the first 2000 characters of the text
  (`text_total` gives the full length) and `elements`, an indented outline
  with one line per element: `[12] button "Play" (pressed)`.
  - **Where the outline comes from:** `Accessibility.getFullAXTree` for every
    frame, with shadow DOM included.
    - Cross-site iframes run in their own process, as their own CDP sessions.
      agentd tracks them as they attach and lists their contents under their
      `iframe "..." (frame host:port)` line.
    - If a frame's tree can't be read, agentd falls back to a selector over
      the DOM, walking open shadow roots.
  - **What's listed:** interactive roles, landmarks for context (headings,
    dialogs, menus, navigation, main, alerts), editable regions, and elements
    that look clickable.
    - "Clickable" means the outermost element with a pointer cursor, a
      `tabindex`, or an `onclick`. It's read from `DOMSnapshot`, because
      handlers attached in script don't show in the tree and are usually
      delegated to the root.
    - Unnamed clickable elements are named by their text.
  - **Each line shows:** the value (never a password's), states (checked,
    pressed, expanded or collapsed, selected, disabled, focused), and
    `offscreen` when the element is outside the viewport.
  - **Stable refs:** a ref is tied to the element (session, backendNodeId)
    for as long as the tab's main document lives, so it keeps its number
    across snapshots and DOM changes. Refs reset when the main frame
    navigates or the tab changes; a stale ref gets a clear error.
  - **Size:** past `max_chars`, the outline is cut with `truncated: true` and
    a hint, never silently. `ref=` returns one section, such as a dialog,
    menu or list.
- **`browser_find(query, limit=20)`** scores the listed elements by word
  overlap with role, name, value, placeholder, title and aria-label, and
  returns the best lines. It makes no model call.
- **`browser_text(offset=0, limit=20000)`** reads the main frame's text, with
  `total` giving the full length.
- **`browser_screenshot(scale=1.0, region=None, png=False)`** writes a JPEG
  (quality 80) or PNG into `<workspace>/.agentd/browser/` and returns `path`,
  `width`, `height`, `scale`, `viewport`, `scroll`, `url` and `title`.
  - **Coordinates:** image pixels are CSS pixels × `scale`, whatever the
    display's pixel ratio: the clip is captured at `scale / devicePixelRatio`,
    and the returned `scale` is measured from the image.
  - **`region=[x0, y0, x1, y1]`** zooms in (scale ≥ 1, up to 4×) and adds
    `origin`, so CSS px = image px ÷ scale + origin.

## Acting

Every acting tool takes an optional `why` (one line), logged with the action
and shown in the live view. Each returns the page afterwards.

- **Clicking:**
  - `browser_click(ref, button="left", clicks=1, modifiers="")`;
  - `browser_click_at(x, y, ...)` clicks a point, in CSS px of the viewport,
    and refuses points outside it.
  - `clicks` 2 and 3 select a word and a line.
  - `modifiers` are combinations such as `cmd+shift`, from cmd/meta, ctrl,
    alt/option and shift.
  - A point click reaches into cross-origin iframes, and a ref click inside
    one adds the iframe's offset in its parent.
- **`browser_hover(x, y | ref)`** waits 0.4 s, so menus that open on hover
  are listed. **`browser_drag(x0, y0, x1, y1)`** follows a slightly curved
  path of 8–15 steps.
- **`browser_scroll(direction="down", amount=3, x, y | ref)`** sends wheel
  notches of 100 px about 40 ms apart, at a point (by default the viewport's
  centre), so it scrolls whatever is under the point. With `ref`, it scrolls
  that element into view. It returns `scroll` and `at_end`.
- **`browser_key(keys, repeat=1)`** takes space-separated chords:
  `"Escape"`, `"Tab Tab Enter"`, `"cmd+a Backspace"`, `"shift+Tab"`, `"F5"`.
  - It covers letters, digits, Enter, Tab, Escape, Backspace, Delete, Space,
    arrows, Home, End, PageUp, PageDown, Insert and F1–F12; any other single
    character is typed as itself.
  - On macOS, cmd+a/c/v/x/z and cmd+shift+z are sent with their editing
    command, because Chrome there doesn't run editing shortcuts from synthetic
    key events.
- **`browser_type(text, ref=None, submit=False)`:** without a ref, it types
  into whatever has focus. The refocus guard holds focus on that element, or
  is skipped when focus is inside an iframe.
- **`browser_select(ref, value)`** picks a native `<select>` option by value
  or visible text and returns the options when nothing matches. Custom
  dropdowns are clicked open instead.
- **`browser_upload(paths, ref=None)`** takes workspace-relative files only:
  absolute paths, `..`, and symlinks out of the workspace are refused.
  - With a ref, the element must be a file input.
  - Without one, the files go to the file chooser the page just opened.
    Choosers are intercepted, so no native dialog ever opens.
- **Navigation and waiting:** `browser_back`, `browser_forward`,
  `browser_reload`, and `browser_wait(seconds=2, text="")`, which waits up to
  10 s, or until the text appears, and returns `found`.
- **Dialogs:**
  - **No hanging:** `alert`, `confirm` and `prompt` arrive as events. While
    one is open, every tool returns `{"dialog": {type, message, default},
    "hint": ...}` at once instead of hanging, and
    `browser_dialog(accept=True, text="")` answers it.
  - **beforeunload:** a "leave this page?" on agentd's own navigations is
    confirmed automatically, and the result says so in `notes`.
- **Downloads** go to `<workspace>/.agentd/downloads/` under their suggested
  name. The next tool result reports
  `downloads: [{name, path, state, bytes}]`. A download over 200 MB is
  cancelled.

## Handing a step to a person

**`browser_ask_human(reason, minutes=10)`** creates an approval of kind
`browser_human` with details `{reason, url, title, tab}`. It goes out on the
usual webhook and in approval lists, and the call blocks until a decision or
the timeout.

- **Outcomes:** any grant means `done`, `deny` means `cancelled`, and
  `timeout` marks the approval expired.
- **Nothing is granted** by the decision. A `note` sent with it
  (`Approvals.decide(..., note=...)`, or `"note"` in
  `POST /v1/approvals/{id}`) comes back to the agent with a fresh snapshot.
- **The agent waits:** while the hand-off is pending, the agent's other
  browser tools get `BrowserAccessError("a person has the browser ...")`.

The live view and the person's input are a Python API for the app that runs
`Browser`:

- **`async for frame in browser.live(max_width=1080, quality=60)`** yields
  screencast frames of the current tab, following tab switches, whenever the
  lease is active.
  - **Each frame:** `jpeg` bytes, `width`/`height` (pixels),
    `css_width`/`css_height`, `scroll`, `url`, `title`, `action` (the agent's
    last tool and `why`), `dialog` (an open JavaScript dialog, which frames
    don't show), and `human` (a hand-off is pending).
  - **Watchers:** several can share one screencast, which stops with the last
    of them.
- **`await browser.human_input(event)`** is allowed only while a hand-off is
  pending. Coordinates are CSS px of the viewport. Events:
  - `{"type": "tap", "x", "y"}`;
  - `{"type": "long_press", "x", "y"}` (a right click);
  - `{"type": "drag", "points": [[x, y], ...]}`;
  - `{"type": "scroll", "x", "y", "dx", "dy"}`;
  - `{"type": "text", "text"}` (into the focused element);
  - `{"type": "key", "keys"}` (chords, as in `browser_key`);
  - `{"type": "back"}`;
  - `{"type": "dialog", "accept", "text"}` (answers an open dialog).

  These are real input events with no jitter. The log records the event
  type only, never typed text. Anything the person navigates to is policed
  like the agent's clicks, and the hand-off grants nothing beyond the lease.

## Scoped sessions

`browser.scoped(scope)` is a second browser held to a `Scope`
(`agentd/devices/browser_scope.py`): its own Chrome, on a clone of the same
base profile. It is for a workflow a person approved once, by what it may
reach, rather than by watching it:

```python
scope = Scope.from_dict({
    "login": "www.example.com", "pages": 20, "minutes": 5,
    "allow": [{"host": "*.example.com"},
              {"host": "www.example.com", "methods": ["POST"], "paths": ["/search"]}]})
session = browser.scoped(scope)
enable_browser_skills(session, tools=its_tools)
...
await session.close()
session.scope_report()
```

- **The rules decide, alone.** A request no rule allows (by host, method
  and path) fails. Nothing is asked: there is no lease, and no host, site or
  login approval. The tools that ask (`request_browser`, `request_login`,
  `request_site`, `browser_ask_human`) aren't registered for it.
- **One login.** Only the scope's login is configured in the session, and
  it needs no approval. A fingerprint is still asked for when its secrets
  are locked in fnox.
- **Limits.** `pages` counts top-level loads; `minutes` runs from the first
  use. Past either, every request fails and the next tool call closes the
  session with the reason.
- **No WebSockets.** The gate sees a request, not what a socket carries
  after it. Pages and worker scripts are given a `connect-src` policy
  without `ws:`, so Chrome refuses to open one; a session that opens one
  all the same is closed.
- **No files** unless `scoped(scope, workspace=...)` gives it a folder:
  downloads are refused and there is nothing to upload.
- **The report** lists the requests made and the ones held back (method,
  host, path, kind, count; never a query string), so a scope that is too
  narrow can be fixed and approved again.

A script run on such a session, as a skill with its own sandbox:
[device-skills.md](device-skills.md).

## Not done

- **HTTP endpoints** for the live view and input under `agentd serve`
  (`GET /v1/sessions/{id}/browser/live`). An app that runs `Browser` in
  process uses the Python API.
- **`DOMDebugger.getEventListeners`** for clickable detection. The pointer
  cursor heuristic catches delegated handlers, which per-node listener
  lookups miss.
- **Batching** several actions into one tool call.

## Tests

The tests are the live ones in `test/test_browser.py` (`AGENTD_LIVE=1`, real
Chrome, local test sites). They cover:
- **Reading:** hover menus and delegated-click rows; a cross-origin iframe
  clicked by ref and at its point; shadow DOM; stable refs across DOM changes
  and their reset on navigation; truncation, `ref=` sections, find and text.
- **Coordinates:** screenshot pixels matched against the page (a red box
  located in the decoded PNG, scrolled and scaled, plus a zoomed region),
  with the click landing where the image says.
- **Keys and scrolling:** cmd+a Backspace, Tab, typing into the focused
  element, Escape, and an inner scroller.
- **Dialogs:** alert and prompt.
- **Forms and files:** select, downloads, and uploads by ref and through the
  chooser, with refusals outside the workspace.
- **Navigation:** back, forward, wait-for-text and reload.
- **Hand-off:** live frames; taps and text landing; the agent kept off;
  input refused outside a hand-off; done with a note; cancelled; typed text
  absent from the logs.
- **The gate:** it holds for point clicks as for ref clicks.

Scoped sessions are in `test/test_browser_scope.py`: the rules and limits
offline, and live a page, a fresh frame and a worker each trying a POST
outside the scope, another host and a WebSocket.
