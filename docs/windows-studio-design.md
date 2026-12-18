# Windows studio: UI/UX contract

The current redesign targets Windows and retains PySide6 6.8.3 and all bot data formats.
The UI is Russian. Dark and light themes share semantic tokens in `studio_theme.py`.

## Navigation and hierarchy

- Work: Эфир, История.
- Bot: Поведение, Зрители, Самостоятельные реплики, Знания канала.
- Tools: Тестирование, Безопасность, Настройки.
- Настройки contains Подключение, Интерфейс and Справка.
- First setup is resumable and optional. It reuses the actual editor screens.
- Keep global Start/Stop visible. Stop ends the whole worker; disabling autonomous participation does not stop rewards.
- Show a primary task before secondary configuration. Put long help and diagnostics in disclosures.

## Shared visual rules

- Orbit uses bundled Nunito (OFL), with Cyrillic: 14 logical pixels/500 weight for body text, 13 for help, 17/700 for sections and 32/700 for page titles. Empty-state headings use 26/700 and supporting paragraphs 15/600.
- Spacing uses 4/8/12/16/24/32; card radius 16, field radius 14, pill buttons radius 22.
- Primary buttons use pale blue with dark ink. All colors come from semantic theme tokens.
- Orbit is the visual direction. Before 1.0.0, the window title, top bar and launch message use Twitch AI Bot v0.9.0 with the current version. From 1.0.0 they use Twitch AI Bot. Keep the journal empty until launch and emit one APP_BUILD record per worker or CLI launch. Interactive movement is finite and the ambient horizon has a restrained continuous drift while visible. All motion respects the animation preference.
- Panels use a restrained diagonal gradient and a faint, continuous blue/violet halo. A cached 2x distance-field texture is stretched in nine slices, without stacked stroke bands or whole-widget graphics effects. Clip halos at scrolled edges; reserve canvas margins along visible panel edges and gaps. The compact icon rail opts out of these margins.
- Header hover uses continuous damped cursor parallax and a brighter halo; leaving or disabling motion resets it. Irregular stars cover the full header on every page, with independent sizes, brightness, phases and periods. Their timer stops when motion is disabled or the window is hidden/minimized. Captions change separately over the live sky in 220 ms: fade the old text out before introducing the new text, without superimposing the two titles. Restore native labels at rest; all other motion durations remain unchanged.
- The visible header drifts up to 4px horizontally and 2.5px vertically over 23–37 second periods, with a subtle light pulse and one satellite revolution per 180 seconds. Limit decorative updates to about 20–25 Hz and use elapsed time for phase. Cache static artwork for the current size, theme, device pixel ratio and statistics visibility. Pause during active scrolling, navigation and disclosure changes, and while hidden or minimized. Resume at the saved phase without moving the caption layout.
- The horizon crescent and orbit ring emit their own diffuse blue light, with a slow nine-second raised-cosine pulse. Breathe the corona's spread and brightness without scaling the body or labels. Draw soft radial gradients on the same header clock; keep the light theme restrained and avoid whole-widget blur effects.
- Numeric fields have a single integrated step rail with a divider and two native hit areas. Empty error messages always collapse. Captions and collapsed disclosures retain their natural height; only editors and lists absorb extra vertical room.
- `studio_motion.SpringMotion` uses analytic critically damped motion on Qt's frame clock. Retargeting preserves position and velocity; all springs settle exactly and have a finite 720 ms tail limit. Native button press/hover, switches, checkboxes, rail selection and inner-tab indicators share it. Hidden controls and reduced motion apply their final state directly. A press released outside its hit area must still return to rest.
- Disclosures spring to their natural content height, including the top gap, while clipping a stable content layout. Measure at the actual width before first show; preserve the wrapped height in the size hint when releasing temporary constraints, avoiding a final shrink. Rapid reversal retains velocity; coalesce width retargets. The enclosing scroll area follows the reveal geometry to bring the opening content into view, keeping the heading visible; collapse anchors the heading. Manual wheel, scrollbar or keyboard scrolling cancels this following. Clip card halos at the reveal boundary and invalidate the enclosing glow canvas throughout the movement to avoid trails. At rest, restore the original height constraints so wrapped text remains responsive. History context, request instructions and autonomous advanced settings use the same disclosure as the other secondary sections. Separate the autonomous reset-instructions action from its divider with 16px of space.
- A closing disclosure clips the existing child layout without temporarily releasing its limits or measuring it again at the same width. Constrain both reveal height limits during motion and hide a collapsed child before restoring its limits. Skip repeated rounded heights. Release the enclosing scroll area's reveal owner after the final geometry update. GlowSurface erases dirty pixels before painting translucent halos. Restrict additional invalidation to the affected region after layout and scroll-copy, keeping the halo clipped at both scroll and reveal boundaries.
- Main navigation, inner tabs and list/detail changes expose native controls immediately. Never capture whole pages or windows with `QWidget.grab()`. Even during rapid navigation, the first click, wheel tick or key reaches the destination exactly once. NavigationSurface and OrbitTabBar retain their continuous indicators. Invalidate only the previous and current rail indicator regions plus an antialiasing margin. Keep the separate, non-overlapping caption fade and finite local control feedback. Only the caption may temporarily suppress its own labels' paint events. Release those filters and images on completion or interruption. Bind deferred work to its QObject so destruction cancels it.
- Behavior and testing modes use the same OrbitTabBar indicator as settings and retain a fixed viewport. Each behavior mode body scrolls independently. Testing actions belong inside the comparison page so changing mode keeps the stack's bottom edge stable. Preserve the hidden combo state and explicit cancellation semantics.
- Viewers and history share travelling row selection with per-pixel list scrolling. Keep the previous history detail visible while its replacement loads in the background, disabling its copy actions until the selected record is ready. Keep viewer drafts and history disclosure choices across records, including intervening records without those sections. Unchanged refreshes preserve the rows, selection motion and reading position.
- Toggle the sidebar width once per action. Reduced motion immediately settles the sidebar, captions, popup fades, indicators, all control and disclosure springs, and both kinds of scrolling. Leave no decorative redraws queued in steady state.
- Theme changes retain the shared selector tree and refresh visible palette brushes in parent order. Apply the current palette to hidden branches before their first paint. Verify actual pixels on every page in both directions. Target at most 50 ms to the first correctly colored settings frame. Animation preferences never rebuild the application stylesheet.
- Shared StudioButton wraps long action captions and sizes their height; short chip labels stay on one line and retain their full natural minimum width. Dropdowns use opaque, padded rows with a selection mark and native keyboard behavior.
- `PopupShape(QFrame)` paints the rounded backing and updates the mask without filtering Qt's private popup container.
- Fit-to-content dropdowns reserve the larger of focused/unfocused padding and round fractional glyph advances up. Both autonomous mode captions must remain complete without resizing the selector on focus, in both themes and at 100%/125%/150% scale.
- Fallback models use a checkable dropdown that stays open while selecting. Checking appends a model to the fallback order; unchecking and rechecking moves it to the end. Space toggles the highlighted row; Enter/Esc closes the popup. Preserve saved/custom IDs and exact priority when updating or invalidating the catalog shared with the primary model. Loading remains explicit; selected fallbacks are drafts until saved. Keep the comma-separated configuration format and allow adding a custom ID.
- Interface preferences expose theme and an animation toggle; do not expose animation durations.
- Panels share a separate title strip, body padding and dividers. History, profiles, knowledge and the stream conversation use native row delegates, not multiline text editors as lists.
- Card headings must have their card as parent before changing visibility; startup must show only the main window, without transient detached headings. Run `tests/smoke_startup.py` for first-run and saved-settings coverage.
- Navigation has a filled selected state without a light outline. Keyboard focus remains distinct from mouse selection.
- The wheel never edits combos, numbers or tab selections, even when they have focus. Open catalogs still scroll. Outer pages, lists and text views use a 72 logical pixel step per wheel detent. A single tick settles in 200–260 ms. Repeated ticks retain continuous velocity and precision trackpad pixels remain direct. Manual scroll changes, hiding and reduced motion cancel the tail. Native scrollbars retain their hit areas with a slim painted thumb.
- All list views, including conversation/history/safety/catalogs, use native per-pixel scroll ranges and the shared PixelScrollController. Text editors and journals use a QTextEdit-backed plain-text adapter with rich input disabled and a literal appendPlainText method; this removes block/line snapping without changing saved strings. Viewport and scrollbar wheel input share one spring, repeated wheel ticks retain velocity, trackpad pixels remain direct, and dragging/programmatic scroll/hiding cancel the tail. Text still hands off at its boundary on the next wheel event; list boundaries retain input. Appending a journal entry follows the bottom only if the reader was already there, retaining their selection and reading position otherwise.
- Outer scroll areas reserve a stable scrollbar gutter, preventing width changes and text reflow during reveals. Observe header minimization through the native window-state signal with a context-bound callback, without filtering every main-window event.
- Switches, checkboxes and buttons use antialiased floating-point geometry. Mouse selection has no extra focus outline; keyboard focus remains visible and stays inside the control bounds.
- Step controls and checkmarks are drawn explicitly and use the shared palette. All numeric editors use NumberInput.
- Text contrast target: at least 4.5:1. Important icons and focus indicators must remain visible in both themes.
- Status uses text plus color. A gray or green pill alone must not carry the meaning.
- Native drawn icons avoid missing glyphs. Use Qt palettes in custom-painted controls.
- Do not use real credentials, personal profiles or chat history for screenshots.

## Responsive behavior

- Default 1240x860; target minimum 800x480, constrained to available screen geometry.
- From 1180px, the menu shows grouped labels and can collapse to a 74px icon rail. Narrow windows default to the rail and can hide it. Keep navigation scrollable with tooltips, accessible names and the app version below the folder button. On compact 800x480 windows, tighten the 74px icon rail spacing so all icons and the version fit without a vertical scrollbar. Below 760px height use the shorter Orbit header. Keep the channel on one line with the full login in its tooltip.
- History exposes single-click status chips (including Молчание and Ошибки) on two compact rows, plus Source and Session dropdowns that collapse behind a Фильтры toggle on compact 800x480 windows so at least one full history row remains immediately visible.
- The status menu includes Проверить возврат for failed, interrupted or unfinished reward attempts. Details show the redemption ID when available. Operators check delivery and points in Twitch manually. An uncertain send never triggers an automatic resend.
- Behavior editor uses full content width without static filler cards. Autonomous promotes key limits (pause, hourly replies, hourly AI requests, selector model, unaddressed toggle) above the fold and renders its live decision feed as structured rows (cleared on new launch). Testing places primary run actions directly below the question and tucks sender options into a disclosure (auto-opened when jumping from a viewer profile).
- Dashboard displays connection states (Чат Twitch, Получение наград, Последний запрос AI) directly without collapsing them, and pairs its autonomous summary strip with live hourly request/reply counters, last decision reason and a quick mode selector (Выкл / Предпросмотр / Публикация) that preserves unsaved drafts.
- Live-apply footer distinguishes confirmed worker revisions (Используется ботом), explicit pending saves (Сохранено · ожидается применение), unconfirmed state (Сохранено · применение не подтверждено) and worker errors (Сохранено · ошибка применения). Worker emits initial revisions for autonomous, safety and context at startup and refreshes safety on disk change.
- Responsive forms use two columns from content width 900.
- MasterDetail switches to list/detail navigation below content width 760 or the combined readable minimum widths of its panes, whichever is larger. Recompute pane limits after layout changes; do not allow a splitter to crush filter labels. The list pane has a scrollable frame so short windows retain readable filters and pagination.
- Reparented panes must be explicitly shown on return to the wide layout.
- Hidden master/detail views defer responsive reparenting until show. Pending resize events must leave inactive pages intact.
- Long editors remain scrollable. Never squeeze their labels and fields to make a large form fit.
- Retain NoWheelComboBox and nested editor-to-page wheel handling.
- Master/detail cards have a 20-pixel splitter gap; verify pane bounds as well as the overall window bounds. Knowledge tabs keep their own list, card and usage scrolling without an outer page scrollbar. In compact detail mode the back action shares the tab row.

## Data and operations

- Draft, saved and used-by-worker are distinct states. Use one footer for current-section state, revert and save. Show Save All when drafts exist outside the visible editor. Ctrl+S and startup still validate all drafts. Keep the focused field visible when the footer appears.
- Connection, behavior and viewers have independent saving and require restart.
- Saving new connection data during a run must not invalidate the running worker's tokens. Invalidate them before the next launch.
- Safety, participation and knowledge keep existing live-application semantics.
- Live toggles use saved values; they never apply unrelated drafts.
- All dirty editors participate in close protection, including autonomous instructions and numbers.
- Global save validates before writing. Files are individually atomic; partial success is reported honestly.
- UI preferences store only appearance, geometry, splitter sizes and setup progress.
- Worker state comes from versioned UI_EVENT data. Chat, EventSub and AI readiness are independent.
- Reconnect clears queued and active rewards while preserving session totals. The dashboard shows the current autonomous wait reason beside hourly usage, separately from the last decision.
- Worker UI delivery uses QProcess's merged stdout/stderr pipe and an incremental UTF-8 decoder. Plain log text must not control status, counters or authorization. Keep the session file as an independent archive; no periodic file polling. Drain EOF and pending lines before finalizing or restarting a process. Bound UI batches and coalesce state rendering so log bursts leave room for interaction and animation.
- Windowed Windows workers can have no Python stdout; use a duplicate of the inherited parent pipe handle. Serialize complete Python log lines from threads and tolerate a closed UI pipe without breaking file logging. Keep legacy file-only worker invocation compatible.
- Twitch confirmation uses a shared-theme card with plain account text, explicit role, copyable code and an allowlisted activation button. Preserve copied feedback across unrelated events. Expired/finished/stopped codes must not stay actionable; failed authorization may retain a plain explanation after process exit. Tests use temporary data, never real tokens.
- Settings revisions are opaque hashes. Never emit prompt text, raw chat, credentials or raw provider errors in UI_EVENT.
- Cancellable operations retain old queues and cancellation objects in old workers. Late results cannot reach a new operation. Poll queues only while awaiting results. Stop on completion, cancellation, failure or shutdown. Navigating away preserves explicit user operations. Diagnostic policy labels refresh on show, settings application and results.
- Dashboard, history and safety refresh on show. Periodic reads require both a visible page and an active worker session. A retained session ID after stop does not authorize polling. Hidden pages and idle windows perform no periodic disk or SQLite reads. With the bot stopped and no work pending, Эфир has at most one active application timer for the header. Hidden windows and reduced motion have none.
- Testing exposes an editable single-model selector above the question. Its default tracks the current model from settings; catalog loading is explicit. Checked comparison models override this selector and are listed beside it.
- The collapsed Контекст эфира section accepts up to 20 recent synthetic lines and an option to use current channel knowledge drafts. Show sender matching, direct cards and creative candidates in the context preview. Simulate an empty usage ledger without reading live conversations, reserving publications or changing quotas.
- The latest published reply on Эфир comes from the existing background history read. Previews and blocked replies never appear as published.
- The stream conversation shows existing reward questions and bot decisions from session history, not an invented full Twitch chat. Queue detail shows confirmed counts rather than fabricated viewers or question text.
- A configured legacy installation dismisses first-run onboarding regardless of the old setup flag. The setup card depends on saved or active connection values, never unsaved form contents.

## Verification

Run unittest discovery and the standalone GUI smoke checks. `tests/smoke_studio_idle.py` exercises visible sessions, idle timers, late reads and user operations during navigation. `tests/smoke_windows_studio.py` checks the first painted card pixels on all pages. The Orbit scripts cover uninterrupted native input, non-overlapping caption pixels, finite control motion, reading position, disclosure geometry, halo clipping and reduced motion in both themes and layouts. Capture settled screens after motion completion.

Run `py -3.12 tests/bench_studio_gui.py` offline with `PYTHONPATH` pointing to `.test-deps`. Use a separate process for each scale and run measurements serially. The temporary fixture uses Fusion and the Qt offscreen backend. It measures the first cold navigation separately, then reports synchronous navigation and time to the first window UpdateRequest over four passes. Scroll steps include processing the paint events. The wheel tail ends when motion stops. The theme measurement reads a card pixel from the flushed backing store. These local timings include event dispatch and depend on machine load.
Use `--screenshots` to capture every page in both themes at wide and compact sizes.
Use QT_SCALE_FACTOR 1, 1.25 and 1.5 in separate processes for DPI checks.
Run `tests/smoke_runtime_transport.py` directly for native offline pipe/auth/lifecycle coverage. Standalone smoke scripts use main(); unittest discovery alone does not execute them.
Run `tests/smoke_orbit_flow.py` directly for variable-height message scrolling, literal text/paste/log-tail preservation, viewport/scrollbar/trackpad input, ambient-orbit bounds and pause/resume, and stable disclosure collapse in both themes/layouts.
Windows packaged checks use `tests/smoke_package.py`; TWITCH_AI_TEST_EXE can select a candidate EXE.

Known verification limitation (2026-10-24): Windows offscreen GUI runs can
intermittently terminate with native 0xc0000005; observed in smoke_gui.py and
smoke_orbit.py, with subsequent reruns passing. The cause remains unlocalized.
Do not interpret a successful rerun or a cosmetic change as a stability fix.

Before a public release, conduct five-user onboarding/usability trials. Local deterministic
tests do not establish that novice users can finish those tasks without help.
