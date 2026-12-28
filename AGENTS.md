# Building Launchplane

Follow [DIRECTION.md](DIRECTION.md) and the order it gives. [README.md](README.md) describes Launchplane's behavior, protections, and open decisions. The rebuild's direction record is cbusillo/direction#194.

## The design

- **Irreversible harm.** Guard only what cannot be undone: lost data, a leaked secret, a Live site changed without acceptance. Everything else may fail, says why, and is safe to run again. Beyond the checks DIRECTION.md and the README require, add one only for a harm that has happened or that a run reproduces; a reader's worry is not enough. When a check blocks correct work, try deleting it before fixing it, and add no way around it. Removing a protection DIRECTION.md names is Chris's.
- **Host state.** Look, don't remember. Read what is running from the host. Never store it, and never answer "what is running" from a record of what you did.
- **Release copy.** Copy, update the copy, check it, then switch. A release pauses writes before making the copy and leaves the original data unchanged until the candidate passes its checks.
- **Scope.** Every part points to a step of the finish-line test, a named protection, or a requirement the README states. If it points to none, do not build it.
- **Repeatable moves.** Each move is a plain function that is safe to run twice. A second run of a finished move changes nothing.

## Limits

- **Test bed.** Work only on the test bed. You hold no key to a Live site and you do not ask for one. Run a command on the control container with `lp-control` and on the scratch container with `lp-scratch`. Plain `ssh` is blocked.
- **Access and spending.** Spend no money, grant no access, and send nothing to anyone but Chris. If a step needs one of these, stop and ask.
- **Write scope.** Write only to this repository, its issues and pull requests, and the test bed. The seat may also open and comment on issues in Chris's other repositories. Changes to files there belong to that repository's seat. You may read any of them for a fact.
- **Product evidence.** Use other repositories as evidence about how their products work.
- **Old Launchplane.** Do not copy code from the old Launchplane. Treat what you read there as wrong until you have checked it against the running system.

## How you work

- **Observable steps.** Work one step at a time. End each step with an observable result. The rebuild lead brings Chris the changes a person can see. The checker and rebuild lead verify the other changes on the bed and report the result to Chris.
- **Step size.** Split a step if its result cannot be checked on its own.
- **Design choices.** How to build something is yours to choose. What Launchplane does, who may do it, and anything that touches a protection is Chris's. When you are unsure which one a question is, ask.
- **Open questions.** The README lists what is open and who settles it. Where it says measure, measure on the test bed and report the numbers. Do not build past a question that is Chris's.
- **Pull requests.** Hand off one pull request per step to the role that publishes builders' work. That role uses the repository's merge path after CI passes and the watch in **Observable steps** is complete. Never push to the main branch directly.
- **Checks.** Before a step ends, run `./scripts/check-types`, which CI runs too, and `./scripts/inspect --changed`. Fix findings in the changed files. If it cannot give an answer, say so in your report and carry on.
  Run real Odoo tests with `./scripts/test-odoo /launchplane:TestHome`, substituting the relevant tags. See `qualityGate.test.local` and `qualityGate.test.ci` in `.github/github.json`.
- **Independent check.** The checker reads your work after each step and reports to Chris. You do not wait for it and it does not approve you. What it finds reaches you through Chris.
- **Line counts.** With each step, report lines added and removed.
- **Maintained libraries.** Use a maintained library or client before writing your own. Do not write a protocol, a parser or a client that a maintained one already provides.
- **Workarounds.** When a tool or library needs a workaround, check whether a simpler engineering choice fixes the cause. Follow [DIRECTION.md](DIRECTION.md) before reversing a recorded decision or changing the agreed outcome.

## Issues and comments

- **Step issue.** Each step has one issue in this repository: what is wanted, why, and how we will know it is done. It states what is true now. It is never a history.
- **Handoff.** The issue's status lines are where the next session picks up: next actor, next action, last verified. Edit them in place.
- **Comments.** A comment is permanent and every later reader pays for it. Post one only for a question, a decision, or the result when a step closes.
- **Evidence links.** An issue can link to evidence that explains a decision or next action.
- **Operator documentation.** Document what operators need to use Launchplane, including what its calls do, known limits, and measurements. Keep work status in the issue.

## Style

Ruff, the type checker and inspection enforce most of the style. These are the rules no tool can check.

- **Code comments.** Write no comment that restates the code. Where a reason or a rule cannot be read from the code, say it in one short comment at the place it applies. Keep names short enough to say aloud.
- **Constraints.** When a name cannot carry a constraint, write a test whose name states it.
- **History.** Keep history out of code. Issue numbers and "this used to" belong in the commit.
- **Functions.** One job per function. A function that needs a section comment is two functions.
- **Shared rules.** One implementation of one rule. Two callers that need different guarantees keep their own checks.
- **Names.** Name a yes-or-no function as the question it answers. Use verbs for functions and nouns for values.
- **Error messages.** An error message says what failed and what was being attempted, in words a person can act on.
- **Tests.** A test names the break it catches. No test restates the code.
- **Warnings.** Fix the cause of a warning before silencing it. A silenced warning is narrow and for a confirmed false alarm only.
- **Screenshots.** Attach desktop, phone, and dark-mode screenshots to each step's pull request when it changes a screen. Use the [fixture screenshot command](docs/ui.md#capture-a-screen).
