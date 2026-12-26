# How Launchplane's screens look and read

Launchplane is an Odoo app. Every screen follows these rules. They come from the Director's reactions while the home screen was designed (November 30, 2026). When a screen breaks one, the screen changes, not the rule. When the Director's reaction shows a rule is wrong, the rule changes here first.

## The home screen

The home screen is a dashboard, not a to-do list.

- Home opens on the last recorded checks with their age, and asks no server first. Each server is then read on its own and its facts replace the recorded ones, so a slow or dead server holds up only its own sites. Its last answer stays on screen for a minute, then reads Unknown. A failed update shows its reason once its server has answered.
- Home shows whether the live sites are up and, after the first visit, changes since the previous look. The serving count appears when every live site has a fresh Up or Down result. Only the watch fixture supplies an approval count.
- Below them, one row per site, in a fixed order. Columns: Preview, Practice copy, Live site (the widest), and Needs you on the right edge. Each row shows the site's kind and Client under its name, and a week of production uptime as a small line.
- Under the product name, Prelaunch and First live release identify sites still preparing for real use. The production check shows whether the site answers independently.
- A row opens its site. The issue, failed update and question links stay on Home.
- On a phone, products needing a look come first, worst first, as cards. Everything else is one line each under Calm.
- Odoo’s app menu opens Sites, Releases, Helpdesk and Administration. Administration holds registration, people, placement, lanes, instances, data sets and hosts.

## Sites

A site opens on the last check with its clock time. The version running now and the recovery actions appear after a fresh reading of the server. The second address is listed without a separate health claim.

The line under it says whether a new version is ready and what's new in it, that the site is up to date, or why Launchplane can't tell. It arrives by itself after the page is drawn. The page asks the git host once when it opens, again when the running version or the pause changes, and otherwise every 30 minutes, because GitHub allows 60 reads an hour without a key. When a version is ready, a box lists what's new with **Release**. The window then says what happens next and asks once. If the build, the running version or what's new changed after the page read them, the window says so and starts nothing.

While the page is open it reads the recorded check every 30 seconds, also behind a window. If the page itself cannot refresh, the last check stays in gray with its time. **Checks stopped** appears only when the server's newest check is more than a minute old.

Two words stay apart. A version is the thing that runs, named by the date it first went live, with the time when two share a date. Going back or changing a key keeps the name. A version that has not gone live has no name yet. An update is the act of changing versions. The list shows each version's saved title under **Changes**, without the form words `Client change:`.

**Activity** brings waiting and past updates together. **Review and accept** opens the existing decision page for the person who can accept. **Go back** appears on the eligible earlier version. Check both versions in the confirmation. Visitors see Back soon during the change, and a bot goes offline. **Pause updates** stops new versions, going back and saved key changes from going live until **Resume updates**, whoever starts them. The Director can still confirm a hotfix. The practice copy keeps updating.

A hold means: leave this alone until someone ends it. Home and the site page show each one as **On hold** with who and since when, beside **Resume** for the live site or **End hold** for Testing. Only the Director sees those buttons. The confirmations say what stops and starts. A hold never ends by itself. One from before this was recorded shows no name or date.

**Speed and restart** appears for the signed-in Director on a Live Odoo site with a registered production server. **Why is it slow?** reads the running site's log once when it opens, and keeps nothing. It compares the last hour, the last day and the worst five minutes by time beyond two seconds per request. When the log starts later than that, the window names the time it starts from. The site counts as busy when requests took up at least 70% of what the web's workers could serve in that period. This is an estimate: the log does not show who was waiting. Only completed requests are counted. The reading stops at the newest 20,000 lines or 8 MiB, and gives up after eight seconds. It keeps numbers only: no addresses, paths, queries or error text. A restart starts a new log, so the restart's own request keeps the counts from the hour before it. **Restart** asks once and shows progress in place of the buttons. Each restart is also listed under Activity. **More power** reads the server when it opens, then shows what the site has, the room on its server and one suggested size. **Use the suggested power** restarts the site with that size. The suggestion doubles the web memory within the available room and adds page loads at the same time only while each keeps at least the memory it had. The window says when the server has no more room, or when the site can already use all of it. Memory limits and worker counts are under **Exact numbers**.

Beside the version, the page gives the time of the newest backup kept for the product's server, even before the backup server has verified it. It says so when that check failed. **Last backup** in amber means the newest is more than two days old. For a site on the main server it uses the host's backup report and that report's own limit. Home leaves the main server’s backup warning out of other live servers. **Backups** appears for the signed-in Director on a site with a database whose server's backups Launchplane can read. The list is read when the tab opens, newest first. **Damage check** is the backup server's own later check: Not yet, Passed or Failed. **Open** loads that backup into Testing after one question. The row then says Opening, or Waiting with the reason above the list, and afterward offers **See Testing**. While a release is preparing Testing, the tab says so and opens nothing. A backup that failed its check has no button. Too old means it was taken before the site's current data folder existed. The **Passwords and keys** tab lists names and opens the existing replacement page. Refreshing the **Practice copy** replaces changes made there. That tab gives the time of the backup it shows.

The Client can see their own updates and the running version when it can be verified. The public check, private settings and administrative controls stay restricted.

## A question for the Director

The question page follows the shape the Director tried on December 21, 2026:

- The product and the headline, then why it matters, the recommended choice with its reason, the other choices, what a senior developer would say, and You do, By when and What I checked when the seat gave them. Empty parts do not show.
- A small gray line with the seat, the question number and the date.
- The conversation, oldest first, like a text thread: the seat's messages on the left, his on the right, each with who and when. His words show exactly as typed. A seat's reading and each answer show as a line in it, and a reading quotes the words it read unless it sits right under them.
- One button per choice, recommended first, or **That's right** and **Not quite** while a reading waits. Once answered, "You answered:" and a quiet **Change answer** take their place; changing shows the answer being replaced beside the choices. A question the seat took back shows "Withdrawn by the seat. No answer was recorded." instead of buttons, and the conversation holds the reason. Below them, one plain box with the placeholder "Or write back" and **Send**.
- The page uses no Odoo chatter: no To, Cc, followers, attachments, notes or activities, and no message on a question sends an email or an inbox notice.

From about 1200 pixels wide, the question and its answer buttons sit on the left and the conversation with its box on the right, each kept to about 75 characters a line. The conversation and its box stay in view while a long question scrolls, and the conversation scrolls on its own, opening at the newest message. Narrower screens keep one column. This is CSS only.

In the box, Enter sends on a computer and Shift+Enter or Alt+Enter starts a new line; Cmd+Enter and Ctrl+Enter send too. On a phone-sized screen, return starts a new line and **Send** sends. Nothing is sent while an input method is composing, when the box is empty, or a second time while a message is sending, and the cursor stays in the box.

The answer area and the box are a small view widget, `launchplane_answer_box`, placed twice: once for the answer and once for the box. A native form cannot keep **Change answer** open without storing a status, and it saves the record before a button runs, which the Director cannot do. The widget checks for new messages every 5 seconds while the page is in view and reloads only when one arrived, so a seat's reply appears without a reload. Each open question page costs one small read every 5 seconds, and nothing while the page is hidden. After a change, its buttons ignore taps for 1.5 seconds so nothing new lands under a finger.

One **Questions** menu holds **Needs you**, **With a seat** and **Settled**. Odoo's top bar opens a menu with entries as a dropdown, so Needs you is its first entry and Home links straight to it. Each is a native list showing product, question and since when. On a phone they show cards. Settled also marks each question Answered or Withdrawn.

The page focuses no button when it opens. Odoo's read-only forms otherwise focus the first primary button, which draws its focus ring before anyone touches it.

## Rules

1. **Color only where there is news.** A healthy cell is a small dot and a label; a healthy screen is quiet. Severity colors:
   - red: Down
   - amber: Stuck, Update failed, Check problem, Backup problem
   - blue: Updating
   - gray: waiting on someone (Awaiting approval, On hold), or not known (Unknown, Backup unknown)
2. **Show the reason where the problem first appears.** Keep the short status label. On the same screen, say in plain words what went wrong and who acts next, and link to the record.
3. **One fixed set of states, each with one meaning:** Up, Updating, Down, Update failed, Stuck, Check problem, Backup problem, Unknown, Backup unknown, Checking, Scheduled, Waiting, Awaiting approval, Not live, Paused. **On hold** is not a state. It sits beside one, so a paused site that answers still says Up. A warning means the problem is known now. The live site's backup on Home is unknown when the current host publication cannot be confirmed. Testing-copy status is separate and shown only for testing. Its existing warnings indicate an unavailable or overdue testing copy, not proof of a production backup. Add a state here before using it on a screen.
4. **Down and Update failed are different.** Down means the site is not answering. Update failed means the previous version still serves; say which version is live.
5. **Never green without a fresh check.** A stale check shows Unknown with its age.
6. **No "you", no questions, no narration.** A decision is a one-line fact plus buttons: "Release 15 · No database changes · About 20 sec offline" with **Approve release** and **View changes**.
7. **Names and numbers, not hashes.** Home names an update by its title and shows no request number. "Release 14", "PR #812 · Fix invoice rounding". A hash appears only in detail views, for whoever needs it.
8. **Human time, written one way:** 40 min ago, 9 hours ago, 6 days ago, Since Nov 24. Never a raw timestamp on the surface.
9. **Truncate the title, never the age or the reason.** The end of a line is usually the part that matters.
10. **Every element says what it is for.** If no one can say what a block is for, or which protection it serves, it goes.

Home saves each person's look across devices after the dashboard has been visible for about ten seconds. The tile and blue dots keep comparing with the previous look while Home stays open. The count covers finished production moves, and dots show finished lane moves and public-check changes including gaps long enough to make the last result stale.

For a Live site, set **Public production address** in Administration under Registration. Use the final HTTPS address if the site redirects to another host. The public check uses DNS and verifies the HTTPS certificate. It never connects directly to the assigned host. Launchplane checks the site every 30 seconds. Open Home tabs read fresh results every 30 seconds. A result more than 60 seconds old at that read shows Unknown. When Home itself cannot refresh, it says so and keeps the last answers in gray with their age.

An anonymous access refusal or a redirect to a known sign-in page on the same site counts as answering. For a DNS or certificate failure, Launchplane checks an independent HTTPS site before and after the probe. If it cannot verify that connection, Home shows Unknown. An unrelated HTTP 503 counts as Down. Launchplane recognizes its own Back soon page.

With the worker's Discord sender configured, two consecutive Down results send one notice to the Director. One fresh Healthy result confirms recovery. After the production lane is registered, Home combines the public result with the host check. Either route can show Down. Both must pass for recovery. A failure on the second route during the same outage sends no second Down notice. Bots keep their private heartbeat and sites without a public address keep their host check. Routine releases and intentional maintenance or pauses stay quiet. When a Live release waits for a person, the existing Cannot tell notice names the next action. If the reason changes before a healthy check, open the site for the current action. A confirmed outage gets its own notice. A waiting release can still be serving. Stale observations cannot count as Down. Launchplane sends one Cannot tell notice after two minutes of consecutive checks that could not verify production from its host. Notices use the product's display name and Eastern time. An outage notice includes the saved release title when the host identifies that release. A recovery notice includes the outage duration when the checks establish it. Managed notices link to the site row on Home. When no check reaches a verdict for a Live product for five minutes, housekeeping sends one Cannot tell notice. It sends another when a fresh verdict returns, even if that verdict is Down. The worker allows five minutes on startup and after the product record changes, including when it becomes Live. Prelaunch stays quiet. If the last check saw production intentionally paused, housekeeping verifies the pause is still in effect before suppressing a gap notice. The outside timer checks Launchplane's own address. It cannot detect a stopped worker or sweep while that address still answers.

## Known limits

A proxy can return a generic web server page with HTTP 200 while the product is down. The public check rejects the stock nginx page. Other default pages can still read as Up.

A sign-in door can return HTTP 401 while the app behind it is down. Home shows Up because the door answers.

A short checker outage can fall entirely between the two HTTPS reference probes. A product request that fails during that gap can show Down.

## How a screen gets right

- Write the three questions the screen must answer at a glance first. For the home screen: is anything broken, does anything need me, what changed since I last looked.
- Design the bad day, not only the good one: something down, a release failed halfway, a stale check, a deployment running, at the same time.
- Look at it rendered, at desktop and phone width and in dark mode, before calling it done.
- Keep what the Director likes unless a review shows it is actually broken. A review can say what is wrong; it cannot say what he likes.
- Native Odoo views first (list, form, chatter, activities). Custom components only where the native view cannot meet these rules.

## Watch Home

After pinning a pull request on the dedicated watch guest, run the pinned
slot's `addons/launchplane/cli/watch-home good` or
`addons/launchplane/cli/watch-home bad` as root. The watch status header
shows the slot under `/opt/launchplane-watch`. Reload Home to see the ten
invented products for that day. Switching builds starts with a fresh slot.

The ages, ticket totals, release summaries, seven-day uptime,
and illustrated action buttons in the watch fixture come from revision 4.
The illustrated buttons and links have no effect. The ordinary dashboard shows
recorded questions, recent release results, backups and current lane health.
The week lines need their own observations before they can be shown. The watch viewer follows the operating system's light or dark appearance.

## Capture a screen

With Docker Compose running, install the headless browser once with `uv run playwright install chromium`. Then run:

```sh
uv run python -m tests.screenshot_view Home --output /path/to/task-evidence
```

Use the view name from its `/odoo/` URL for another Launchplane screen, such as `launchplane-lanes`. For a view that loads its content separately, pass `--ready` with a CSS selector for that content. The command builds the checkout, creates a disposable Odoo fixture, and saves desktop, phone, and dark-mode PNGs.

The watch instance uses the beds Authentik application. Set `watch_viewer_login` in the trusted guest's `/etc/launchplane-watch/settings.json` to the existing viewer's verified Authentik address. On an already installed slot, run `scripts/configure-watch-viewer SLOT VERIFIED_EMAIL` once from the trusted driver. Subsequent fresh slots prepare the same viewer before taking traffic. A setup refusal keeps the old slot serving. Correct the address in the guest settings and retry the installation. Omitting the field leaves viewer setup manual.

## Launchplane theme

The `launchplane_theme` addon holds the colors, Inter and Space Grotesk, and
corner sizes. Home and Odoo's native screens use the Odoo appearance setting.
Lists, forms, and wizards use Odoo's compact layout with rounded surfaces.
The addon also styles Odoo's own sign-in form. The watch and production sign-in
flow opens Authentik's hosted page, whose appearance is set in Authentik.

The button sizing rule applies to Home's decision buttons and the main actions in native Odoo
forms and wizards. Buttons are 32 px tall with 6 px corners. The primary action
has a 1.5 px blue outline and blue text. The secondary action has a 1 px gray
outline and gray text. On phones the tap area is 44 px tall.
