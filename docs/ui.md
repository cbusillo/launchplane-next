# How Launchplane's screens look and read

Launchplane is an Odoo app. Every screen follows these rules. They come from the Director's reactions while the home screen was designed (November 30, 2026). When a screen breaks one, the screen changes, not the rule. When the Director's reaction shows a rule is wrong, the rule changes here first.

## The home screen

The home screen is a dashboard, not a to-do list.

- Home opens on the last recorded checks with their age, and asks no server first. Each server is then read on its own and its facts replace the recorded ones, so a slow or dead server holds up only its own sites. Its last answer stays on screen for a minute, then reads Unknown. A green dot also ends a minute after its check, whatever else happens, and time a computer sleeps counts. A failed update shows its reason once its server has answered.
- The boxes on top say how much needs you, whether the live sites are up, and which were updated today. **Needs you** is the sum of the numbers in the rows, and the open questions about no site. Pressing it shows only the sites that need you and opens them, with a line that leads to the other questions. When only those wait, it opens them at once. Pressing it again brings back the rest.
- Below them, one row per site. A site that is down comes first, then what needs you, then other trouble, then the rest. Columns: Preview, Testing, Live site (the widest), and Needs you on the right edge, which counts open questions, work that waits for you and people waiting. The column headings stay in view. Each row shows the site's kind and Client under its name, and a thin line for the last seven days, half a day at a time: it drops where the site was down for five minutes or more, or is down now. Shorter times, such as an ordinary update, count in the percentage only.
- **Last 7 days** is the share of checked time that the live sites were up. It is rounded down, so a short outage never reads 100%. Time nobody checked, a planned pause and an update are left out. The numbers come from the same record as **Uptime** on the site's page. The line beside each live site shows the same seven days, half a day at a time. It drops for an outage of five minutes or more. Where nobody checked it is gray and dotted, and the tooltip says since when a new site is watched. A live site nobody checked all week is dotted all along. Launchplane can't see itself being down, so its own line comes from the [address check outside](../README.md#send-down-and-recovery-alerts), and its time counts in the share too. That line is green only while the last look from outside found it up. When that look is more than three minutes old, the tooltip says when it was.
- Home is Odoo's own kanban view with styling. Only what keeps it live is ours: it fills the rows, reads each server by itself every 20 seconds, and orders them.
- Under the product name, Prelaunch and Going live identify sites still preparing for real use. The production check shows whether the site answers independently.
- A row opens in place and closes again, and several can be open. A closed row keeps the site's summary. The Director also sees open issues with their seven-day change and finished changes that have stalled. An open one leads with one box in its color: what is wrong, what it waits for, its main button and at most one other. Anything else that waits stands under it. Then come the last versions, the backup and check, and links. It is the site's own form, laid out for a row, so its buttons ask the same questions and make the same checks. A closed row asks no server and not the git host. A site that is down when Home opens starts open. An open row keeps its place in the form when its site moves, and is still open after going to another page and back. The name opens the site's page. A site on hold says so in its lane, and its hold ends from the open row. When a site is down and an earlier version is ready, the box has **Go back**.
- A person who waits for an answer from a test site's House Assistant shows in the site's open row, with who, where and since when, and counts under **Needs you**. It appears and goes as soon as Launchplane knows, on every open Home. It adds **No seat is listening** while that is so. That goes as soon as a seat starts, and comes back within three minutes after one stops. Only the Director sees it.
- On a phone the same rows stand under **Needs a look** and **Calm**. A calm site is one line, with the Director's GitHub counts below it.
- Odoo’s app menu opens Sites, Helpdesk and Administration. A Client’s has Sites and Helpdesk. Administration holds registration, people, placement, lanes, instances, data sets and hosts.

## Sites

A site opens on the last check with its clock time. The version running now and the recovery actions appear after a fresh reading of that site's own servers, so another site's slow server never holds the page up.

The line under it says whether a new version is ready and what's new in it, that the site is up to date, or why Launchplane can't tell. A version is ready once Testing runs it and it passed there. An Odoo version also needs a pass [on live data](../README.md#check-a-version-on-fresh-data) at most 24 hours old. Until then the line says it is being tested, what it waits for, or that it failed. **Check again** appears when a check failed, was stopped or is too old. It arrives by itself after the page is drawn. The page asks the git host once when it opens, again when the running version, the pause or a Testing hold changes, and otherwise every 30 minutes, because GitHub allows 60 reads an hour without a key. When a version is ready, a box lists what's new with **Release**. The window says only what happens to the site, and asks once. A bot or a site with a database will be offline for a moment; a plain website switches while it stays up, so its window says nothing. It also asks [when it goes live](#when-a-release-goes-live). When a Client decides, the window says only whom it asks, and its button is **Ask**. If the build, the running version or what's new changed after the page read them, the window says so and starts nothing.

After **Release** the window closes and the same box follows the release: going live, then live since a time. While a site with a database is updating, Odoo's status bar under that line shows Backup, Update and Final checks with the current step marked; a phone shows the current step only. One line under it says what is happening now, such as copying the data, testing the new version or putting the old one back. It is told only from the actions the release has recorded, and it changes as they are. Then each finished step has the time it was confirmed, with seconds. Backup is finished when the site closes, because a release closes it only after the backup passed. Update is finished when the new version's address is confirmed, so the site is open during Final checks, while scheduled jobs start again and the old version is removed. While the site is offline, the box counts how long, in minutes and seconds, also when the release is stuck. Afterward it says how long the site was offline; if it closed twice, that is the longer time. A saved key change has no box, so the same steps show under the page's own line. A bot, a plain website and a first release show no steps, because their records don't say which one they are on. It reads Launchplane's records, not the site, so a change shows within a second or two. The rest of the page waits for the servers. When a Client decides, when it waits for its time or for other backup work on the same server, or when someone has to act, the box says that instead. If it stops, the box says so with a short reason when one is known, names the version still running, and links to **Details**. The same version is then offered with **Try again**, which makes every check **Release** makes. A release waiting for its time says when it goes live and has **Change time** and **Cancel**. **Change time** shows only to whoever accepted it. Once it is starting, the buttons say so and change nothing. If it didn't start within an hour of its time, the box says so, with why when that is known, and keeps both buttons. When a Client accepted it, the box names them as the one who can pick a new time, and their own page says **Didn't start**. When a newer version is ready, the box offers it beside the waiting one. Its window says that it replaces the waiting one and starts from its time. Only the Director can do this for their own sites. Going back ends in the same box. A result stays for a day; a failure stays until the next release.

Opening a version in the list shows what that release did: its date and what changed, who released it and when, how long the site was offline, then Backup, Update and Final checks. Each step gives its length and a few plain lines with their times. All of it is read from what the release recorded, so earlier releases show it too, and nothing extra is kept. It never says the version is live now, since only a fresh check can. The offline time is the site's server's own, rounded up, and the lines have Launchplane's clock, so the two can differ by a second or so. A part the records can't tell is left out: a bot, a plain website and a first release show no steps, a backup whose start was not recorded has no length, and a release that closed the site twice has no length for its update. A release that ended early shows the steps it reached, and the last one says **Stopped here**. A new try after going back starts again at Backup. While a release runs, the page shows the steps so far. **Details** holds what agents need: lane, work, build, waits, errors, attempts and every recorded action. Only administrators see the steps and the recorded actions. Everyone else gets the site, one line about the release, what it waits for if they work on it, and the rest under **Details**. Other work, such as a refresh, opens the same page without steps.

While the page is open it reads the recorded check every 30 seconds, also behind a window. If the page itself cannot refresh, the last check stays in gray with its time. **Checks stopped** appears only when the server's newest check is more than a minute old.

Two words stay apart. A version is the thing that runs, named by the date it first went live, with the time when two share a date. Going back or changing a key keeps the name. A version that has not gone live has no name yet. An update is the act of changing versions. The list shows each version's saved title under **Changes**, without the form words `Client change:`.

**Activity** brings waiting and past updates together. **Review** opens the existing decision page for the person who can accept. **Go back** appears on the eligible earlier version. Check both versions in the confirmation. The version you left is still offered afterward, under "You went back from this version", until a newer one is ready. Visitors see Back soon during the change, and a bot goes offline. **Pause updates** stops new versions, going back and saved key changes from going live until **Resume updates**, whoever starts them. The Director can still confirm a hotfix. Testing keeps updating.

A hold means: leave this alone until someone ends it. Home says **On hold** in the site's lane. Its open row and the site page add who and since when, beside **Resume** for the live site or **End hold** for Testing. Only the Director sees those buttons. The confirmations say what stops and starts. A hold never ends by itself. One from before this was recorded shows no name or date.

**Changes** lists the site's open changes for an administrator: the plain title, one of the eight labels below, who acts next and, once its preview has opened, a link to it. Opening a change shows the rest, such as what the Client said and what is in the way. **Ask Client**, or **Ask again** after the first time, and **Merge** sit beside each change they can work on. Each makes every check when it is pressed, and a window says what is in the way and who acts next when it can't go ahead. If the preview has to start first, one press is enough: the change shows **Preparing**, and the worker asks the Client once the preview is ready, even with no page open. A newer version of the change or a new Client ends that wait. So does a preview whose start was cancelled or failed. The change then offers the button again and says why when it is opened, and pressing it starts the preview again. The Client's answer replaces the wait within half a minute. A version the Client declined can't be asked about again until it changes, unless the Client takes the answer back. When a preview has no server, **Ask Client** offers the servers. **Merge** opens a window that says what happens, and asks for the reason when no Client sees the change. The list reads the git host when the page opens and every two minutes while it is in view. If it can't, the reason takes the list's place.

| Label | Meaning |
| --- | --- |
| In progress | An agent, a reviewer or GitHub's checks are still on it. |
| Stuck | It can't go on until you do something out of the ordinary. |
| Ready to show | You can ask the Client now, or ask again because it changed. |
| Preparing | Launchplane is getting its preview ready, then asks the Client. Or someone pressed **Merge**, and Launchplane is updating it first. |
| With Client | The Client was asked and hasn't answered. |
| Approved | The Client said it looks right. Launchplane merges it by itself. |
| Declined | The Client said it isn't right. |
| Ready to merge | It is finished and needs no Client. If it is only behind, Launchplane updates it first. |

**Next** and the label always agree: what waits for you is never In progress, and what an agent must act on is never Stuck. A reason without a label of its own follows who acts next. Launchplane never merges its own changes, so on its own site they read In progress, with an agent next and no buttons. The reason itself is inside the opened change.

**Uptime** lists when the site went Up, Down or Not checked, newest first, with why and how long it lasted. It is for administrators and nobody can change it. **Filter** opens the same list with Odoo's filters. Every change has a row, so one failed check shows as Down even though an alert waits for a second one. **Not checked** covers a server that didn't answer, a check Launchplane couldn't start, a planned pause and an update or maintenance, each on its own row. A site whose scheduled jobs are off still counts as Up. Time when Launchplane itself wasn't checking is never counted into how long something lasted: the next check starts a new row. The newest row counts up to the last check.

**Server** appears for the signed-in Director on a Live Odoo site with a registered production server. **Performance** reads the running site's log once when it opens, and keeps nothing. It compares the last hour, the last day and the worst five minutes by time beyond two seconds per request. When the log starts later than that, the window names the time it starts from. The site counts as busy when requests took up at least 70% of what the web's workers could serve in that period. This is an estimate: the log does not show who was waiting. Only completed requests are counted. The reading stops at the newest 20,000 lines or 8 MiB, and gives up after eight seconds. It keeps numbers only: no addresses, paths, queries or error text. A restart starts a new log, so the restart's own request keeps the counts from the hour before it. **Restart** asks once and shows progress in place of the buttons. Each restart is also listed under Activity. **Resize** reads the server when it opens, then shows what the site has, the room on its server and one suggested size. Pressing **Resize** there restarts the site with that size. The suggestion doubles the web memory within the available room and adds page loads at the same time only while each keeps at least the memory it had. The window says when the server has no more room, or when the site can already use all of it. Memory limits and worker counts are under **Details**.

Beside the version, the page gives the time of the newest backup kept for the product's server, whether or not the backup server has verified it yet. It says so when that check failed. **Last backup** in amber means the newest is more than two days old. For a site on the main server it uses the host's backup report and that report's own limit. Home leaves the main server’s backup warning out of other live servers. For a live site on its own server, Home reads the same backup after that server has answered, and shows it to the Director only when something is wrong with it. The **Keys** tab lists names and opens the page that replaces them. **Refresh** on the **Testing** tab replaces changes made there.

A Client decides on their own Testing site, from [the bar](odoo.md#show-a-release-on-the-clients-testing-site). If it's Launchplane, it's Odoo (the Director, December 28, 2026). A link to a change or a release opens that record's own Odoo form: what changed, a link to look at it, and the buttons under the title. The title is the thing itself: a change's plain name, or a release's site and version date. What kind it is sits small above it, and the notes don't repeat the title. A change has **Looks right** and **Not right**, a release **Accept** and **Reject**, and an urgent fix that is already live **Keep** and **Reject**. They aren't in Odoo's header, because a phone folds every header button after the first behind an arrow. Each opens Odoo's own pop-up, which asks one short question. It adds a line only for what can't be undone, and for Accept, which says that exactly this version goes live and how long the site was offline last time, and asks [when](#when-a-release-goes-live).

Once answered, the form and **Answers** show one label: Approved, Declined, Changed, Kept, Rejected, Scheduled, Waiting, Going live, Going back, Live, Released, Jobs off, Went back, Failed, Cancelled, Replaced, Expired or Taken back. Live needs a fresh check that sees this version answering, as on the bar. Without one it says Released. A reason shows under it on the form. Who answered, when it goes live, why it waits and the exact version are under **Details**. A rejected release offers **Accept after all** while that version can still go live. An accepted release keeps **Reject** and, while it waits for its time, **Change time** until it starts. While a release is under way the form reads itself again, as the site's page does.

The bar on a Client's own Testing site is the one exception. Its buttons open the same form in the same tab, and **Open testing** there leads back to the site.

A Client signs in to their site's page, or to the list of sites when they have more than one. The list says what waits on each. On the page, every change and release that waits comes first, each with one button, **Review**. **Answers** keeps what they answered, with **Undo** beside a change they said isn't right while that still counts. **Tickets** lists the site's tickets, opens each with its conversation, and starts a new one. Only a question that still counts waits: a newer version of a change, or a release that expired, takes its place or leaves. The addresses of the two old lists, `/release-reviews` and `/change-reviews`, lead to the same place.

The Client can see their own updates and the running version when it can be verified. The public check, private settings and administrative controls stay restricted.

### When a release goes live

The same three choices appear wherever someone accepts a release or changes its time: **Now**, **2:00 AM** and **Pick a time**. The line under them gives the day, the time and the time zone. When the Client's hours are set, a badge beside it says what kind of time it is: During business hours (red), Within an hour of business hours (yellow) or Outside business hours (green). The words always come with the color. Without hours there is no badge. These are Odoo's own radio, date and time, and badge fields. Odoo's list of times has no colors of its own, and a phone shows its own time picker.

## A question for the Director

The question page follows the shape the Director tried on December 21, 2026:

- The product and the headline, then why it matters, the recommended choice with its reason, the other choices, what a senior developer would say, and You do, By when and What I checked when the seat gave them. Empty parts do not show.
- When an answer would replace a decision made under another question, a marked box above that says so first: the older answer with its date and question, his words then, why it was asked, what changed, and which choice keeps it. After he answers, the box says **This replaced** or **In force**. The older question says **Replaced** with a link to the newer one, and its **Change answer** and **Retract answer** are gone. When he has retracted the older answer meanwhile, the box says so, and the newer answer stands by itself.
- A small gray line with the seat, the question number and the date.
- The conversation, oldest first, like a text thread: the seat's messages on the left, his on the right, each with who and when. His words show exactly as typed. A seat's reading and each answer show as a line in it, and a reading quotes the words it read unless it sits right under them.
- One button per choice, recommended first, or **That's right** and **Not quite** while a reading waits. Once answered, "You answered:" and a quiet **Change answer** and **Retract answer** take their place; changing shows the answer being replaced beside the choices. A question the seat took back shows "Withdrawn" instead of buttons, and the conversation holds the reason. Below them, one plain box with the placeholder "Or write back" and **Send**.
- The page uses no Odoo chatter: no To, Cc, followers, attachments, notes or activities, and no message on a question sends an email or an inbox notice.

From about 1200 pixels wide, the question and its answer buttons sit on the left and the conversation with its box on the right, each kept to about 75 characters a line. The conversation and its box stay in view while a long question scrolls, and the conversation scrolls on its own, opening at the newest message. Narrower screens keep one column. This is CSS only.

In the box, Enter sends on a computer or tablet and Shift+Enter or Alt+Enter starts a new line; Cmd+Enter and Ctrl+Enter send too. On a phone, return starts a new line and **Send** sends. Nothing is sent while an input method is composing, when the box is empty, or a second time while a message is sending, and the cursor stays in the box.

The answer area and the box are a small view widget, `launchplane_answer_box`, placed twice: once for the answer and once for the box. A native form cannot keep **Change answer** open without storing a status, and it saves the record before a button runs, which the Director cannot do. The widget checks for new messages every 5 seconds while the page is in view and reloads only when one arrived, so a seat's reply appears without a reload. Each open question page costs one small read every 5 seconds, and nothing while the page is hidden. After a change, its buttons ignore taps for 1.5 seconds so nothing new lands under a finger.

**Questions** is one native list of every question, with its product, status and since when: the time for the first 24 hours, then the date. On a phone it shows cards. It opens with the **Needs you** filter on, which can be taken off like any Odoo filter. **With a seat**, **Answered** and **Withdrawn** are filters beside it, and it groups by status, product, seat or, under **Since**, month. The links to the three older lists open it with their own filters on. Keys to renew and "Nothing needs you" show only while **Needs you** is on.

The page focuses no button when it opens. Odoo's read-only forms otherwise focus the first primary button, which draws its focus ring before anyone touches it.

## Rules

The Director set the first four on December 26, 2026.

1. **A label is a word or two.** It is never a phrase.
2. **No sentence sits beside a button.** If it helps, it is the button's tooltip. A phone shows no tooltip, so nothing a person needs may live only there.
3. **What will happen is said once, in the confirmation.** A page that acts with no confirmation says it beside the button.
4. **Other text appears only when something is wrong or waiting.** Reassurance goes. How things work goes behind **Details** or in these docs. An error text written for agents also goes behind **Details**; the page says **Needs you** or **Needs an agent**.
5. **Color only where there is news.** A healthy live site is one small green dot, and nothing says Healthy. Red: Down. Amber: Stuck, Update failed, Check problem, Backup problem. Blue: Updating. Gray: waiting on someone, on hold, or not known.
6. **One fixed set of states, each with one meaning:** Up, Updating, Back soon, Down, Update failed, Stuck, Check problem, Backup problem, Unknown, Backup unknown, Checking, Scheduled, Waiting, Awaiting approval, Not live, Paused. **On hold** is not a state. It sits beside one, so a paused site that answers still says Up. A warning means the problem is known now. Add a state here before using it on a screen. A change has [its own eight labels](#sites).
7. **Down and Update failed are different.** Down means the site is not answering. Update failed means the previous version still serves; say which version is live.
8. **Never green without a fresh check.** A stale check shows Unknown with its age. A copy shows every site as it was when copied, and says once when that was.
9. **Names and human times.** An update has a title and a version has a date. Hashes and request numbers stay behind **Details**. Times read 40 min ago, 9 hours ago, Since Nov 24. On Home a time under a minute says nothing, because fresh is what it should always be. Truncate the title, never the age or the reason.

Every live site says Up while it answers, and under it when its version went live: **Updated 3:30 PM** today, **Updated yesterday**, then **Updated Dec 27**, in Eastern time. New keys on the same version don't count as an update. The opened row's **History** names the version. Testing says the date of the version it runs. Under it, Home shows the age of the live backup that supplied the serving data, counted in calendar days in Eastern time. The opened Home row shows each preview's own data age beside its link. The page shown while a preview is asleep or starting also shows that age. A site without data has no age line. When Launchplane can see the copy but cannot trace its backup, it says **Data age unknown**. More than one preview shows as a count, and the opened row lists each one; a preview in trouble shows in place of the count. A preview still opening for the first time says **Updating**. A site that hasn't moved here says **Not moved** and has no **Updated** line, because Launchplane doesn't know its version. Launchplane itself says Up, since whoever reads Home got it from there. On a copy the line is empty, because only the server knows which version runs. After a failed update the site says **Still up**, with that line for the version that serves. **Updated today** counts the live sites that got a version since midnight Eastern, each once. While an update that failed today is unsolved, it says only **1 failed**, in red.

Home mentions a GitHub change only when it has waited half an hour for Launchplane itself. A new change is looked at within 30 seconds and a failed look is tried again every five minutes, so by then about six tries failed. A sleeping preview and an approved change wait for something else, so they never count, and a change with no build yet isn't kept waiting.

For a Live site, set **Website** in Administration under Registration. Use the final HTTPS address if the site redirects to another host. Without an address, a live website whose pages time out counts as not read, so its down notice can come late or not at all. The public check uses DNS and verifies the HTTPS certificate. It never connects directly to the assigned host. Launchplane checks the site every 30 seconds. A site's [second production name](the-move.md#keep-a-second-production-name) is checked with it. That name may show the site or send visitors to the first name. If only the second name fails, the site stays Up and keeps its uptime. The open row on Home and the site's page name that address, and after two failed checks the Director gets one message about it. There is no message when it works again. Home expires the result at 60 seconds. Open Home tabs read fresh results every 20 seconds.

An anonymous access refusal or a redirect to a known sign-in page on the same site counts as answering. For a DNS or certificate failure, Launchplane checks an independent HTTPS site before and after the probe. If it cannot verify that connection, Home shows Unknown. An unrelated HTTP 503 counts as Down. Launchplane recognizes its own Back soon page.

With the worker's Discord sender configured, two consecutive Down results send one notice to the Director. One fresh Healthy result confirms recovery. After the production lane is registered, Home combines the public result with the host check. Either route can show Down. Both must pass for recovery. A failure on the second route during the same outage sends no second Down notice. Bots keep their private heartbeat and sites without a public address keep their host check. Routine releases and intentional maintenance or pauses stay quiet. When a Live release waits for a person, the existing “Can’t check” notice names the next action. If the reason changes before a healthy check, open the site for the current action. A confirmed outage gets its own notice. A waiting release can still be serving. Stale observations cannot count as Down. Launchplane sends one “Can’t check” notice after two minutes of consecutive checks that could not verify production from its host. Notices use the product's display name and Eastern time. An outage notice includes the saved release title when the host identifies that release. A recovery notice includes the outage duration when the checks establish it. Managed notices link to the site row on Home. When no check reaches a verdict for a Live product for five minutes, housekeeping sends one “Can’t check” notice. It sends another when a fresh verdict returns, even if that verdict is Down. The worker allows five minutes on startup and after the product record changes, including when it becomes Live. Prelaunch stays quiet. If the last check saw production intentionally paused, housekeeping verifies the pause is still in effect before suppressing a gap notice. The outside timer checks Launchplane's own address. It cannot detect a stopped worker or sweep while that address still answers.

## GitHub work counts

Home shows the open issue count and any seven-day change. It also shows
finished changes if merging is on hold or a finished change has waited over
a day. Launchplane uses the readiness and check times it can verify for the
current head. Sites with no known source repository have no work-count line on
Home.

The site page lists issues that name the Director next, then issues that name
the Client. Each title opens its specific GitHub issue. The oldest known wait
comes first. When more than five issues name the same person, **and … more**
opens the rest on the page. An issue with an unreadable start has no age. The
worker uses dated status lines and, where available, GitHub's versions of
edited status lines to find when the issue last began naming the same person.
Work in progress and work nobody has started have plain counts followed by
one link to all open GitHub issues. The dependency dashboard is excluded.
Finished changes keep their own line and link. A merge hold or an unanswered
merge server appears beside that count. Zero counts and empty lines disappear.

The worker reads GitHub every five minutes and holds a recent answer for up
to 20 minutes. When a read fails and a recent answer is still visible, its age
appears once. A number that cannot be read remains unavailable. The worker
asks the existing App for a separate token limited to the repository’s Issues
read permission. Pull request counts use their own read token. Home omits
the issue count when the App lacks issue access, and the site page explains
why. Other issue read failures remain visible on Home.

## Known limits

A proxy can return a generic web server page with HTTP 200 while the product is down. The public check rejects the stock nginx page. Other default pages can still read as Up.

A sign-in door can return HTTP 401 while the app behind it is down. Home shows Up because the door answers.

A short checker outage can fall entirely between the two HTTPS reference probes. A product request that fails during that gap can show Down.

## How a screen gets right

- Write the three questions the screen must answer at a glance first. For the home screen: is anything broken, does anything need me, what was updated today.
- Design the bad day, not only the good one: something down, a release failed halfway, a stale check, a deployment running, at the same time.
- Look at it rendered, at desktop and phone width and in dark mode, before calling it done.
- CI runs every test in `addons/launchplane/static/tests` in a browser, at desktop and phone size.
- Keep what the Director likes unless a review shows it is actually broken. A review can say what is wrong; it cannot say what he likes.
- Native Odoo views first (list, form, chatter, activities). Custom components only where the native view cannot meet these rules.

## The icon on a phone's home screen

Add to Home Screen gives Launchplane's own icon and name, and opens it as an app at Home. Testing and previews are called LP Testing and LP Preview, and their icons carry a yellow band with TEST or PREVIEW. The name and the icon come from which site it is, because a copy is made from the live site's data.

All sizes are drawn from one plane by `scripts/draw-icons`, which needs `rsvg-convert`. Phones often ask for these files without the sign-in, so [the front door](../deploy/odoo/production/door.conf) lets out the manifest and the icons it lists, and nothing beside them. It never passes a sign-in along with them.

## Capture a screen

With Docker Compose running, install the headless browser once with `uv run playwright install chromium`. Then run:

```sh
uv run python -m tests.screenshot_view Home --output /path/to/task-evidence
```

Use the view name from its `/odoo/` URL for another Launchplane screen, such as `launchplane-lanes`. For a view that loads its content separately, pass `--ready` with a CSS selector for that content. The command builds the checkout, creates a disposable Odoo fixture, and saves desktop, phone, iPad (upright and sideways), and dark-mode PNGs. The Director mostly works on an iPad. Add `--lane testing` or `--lane preview` to see the view as a copy of Launchplane shows it. The sites are invented. Never publish a picture of a real copy.

To check a page on Launchplane's own Testing or a preview before the Director gets its link, open it as the agent:

```sh
uv run python -m tests.screenshot_copy https://launchplane-testing.shinycomputers.com/odoo/launchplane-home --output /path/to/private/task-evidence
```

It signs in through Authentik as `launchplane-watch-viewer` and saves the same pictures. It signs out at the end. It sets the agent's own account on the copy to follow the device's dark mode. It runs on the Mac whose login Keychain holds that account's password, reads it as it types it, and types it only on the sign-in server. It opens only Launchplane's Testing and previews, and starts each run with a new browser. If the Keychain asks for permission, stop: the Director answers that. The pictures show real names and tickets, so it refuses to save them in any checkout. Keep them private and delete them when the check is done.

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
