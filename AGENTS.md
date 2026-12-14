# Building Launchplane

Follow [DIRECTION.md](DIRECTION.md) and the order it gives. [README.md](README.md) describes Launchplane's behavior, protections, and open decisions. The rebuild's direction record is cbusillo/direction#194.

## The design

1. Guard only what cannot be undone: lost data, a leaked secret, a Live site changed without acceptance. Everything else may fail, says why, and is safe to run again.
2. Look, don't remember. Read what is running from the host. Never store it, and never answer "what is running" from a record of what you did.
3. Copy, update the copy, check it, then switch. A release pauses writes before making the copy and leaves the original data unchanged until the candidate passes its checks.
4. Every part points to a step of the finish-line test, a named protection, or a requirement the README states. If it points to none, do not build it.
5. Each move is a plain function that is safe to run twice. A second run of a finished move changes nothing.

## Limits

6. Work only on the test bed. You hold no key to a Live site and you do not ask for one. Run a command on the control container with `lp-control` and on the scratch container with `lp-scratch`. Plain `ssh` is blocked.
7. Spend no money, grant no access, and send nothing to anyone but Chris. If a step needs one of these, stop and ask.
8. Write only to this repository, its issues and pull requests, and the test bed. You may read any of Chris's repositories for a fact.
9. Use other repositories as evidence about how their products work.
10. Do not copy code from the old Launchplane. Treat what you read there as wrong until you have checked it against the running system.

## How you work

11. Work one step at a time. End each step with an observable result. The rebuild lead brings Chris the changes a person can see. The checker and rebuild lead verify the other changes on the bed and report the result to Chris.
12. Split a step if its result cannot be checked on its own.
13. How to build something is yours to choose. What Launchplane does, who may do it, and anything that touches a protection is Chris's. When you are unsure which one a question is, ask.
14. The README lists what is open and who settles it. Where it says measure, measure on the test bed and report the numbers. Do not build past a question that is Chris's.
15. Hand off one pull request per step to the role that publishes builders' work. That role uses the repository's merge path after CI passes and the watch in step 11 is complete. Never push to the main branch directly.
16. Before a step ends, run `./scripts/inspect` and fix what it finds. If it cannot give an answer, say so in your report and carry on.
    For Odoo tests, set `ODOO_DEVKIT_REPO` and `ODOO_SHARED_ADDONS_REPO` to the pinned sources and `ADDON_TEST_OUTPUT` to an absolute task-evidence directory. From the repository root run `bash -euo pipefail -c "$(jq -er .qualityGate.test.addonOdoo .github/github.json)"`. Report any runner failure with its evidence instead of building a substitute harness.
17. The checker reads your work after each step and reports to Chris. You do not wait for it and it does not approve you. What it finds reaches you through Chris.
18. With each step, report lines added and removed.
19. Use a maintained library or client before writing your own. Do not write a protocol, a parser or a client that a maintained one already provides.
20. When a tool or library needs a workaround, check whether a simpler engineering choice fixes the cause. Follow [DIRECTION.md](DIRECTION.md) before reversing a recorded decision or changing the agreed outcome.

## Issues and comments

21. Each step has one issue in this repository: what is wanted, why, and how we will know it is done. It states what is true now. It is never a history.
22. The issue's status lines are where the next session picks up: next actor, next action, last verified. Edit them in place.
23. A comment is permanent and every later reader pays for it. Post one only for a question, a decision, or the result when a step closes.
24. An issue can link to evidence that explains a decision or next action.
25. Document what operators need to use Launchplane, including what its calls do, known limits, and measurements. Keep work status in the issue.

## Style

Ruff, the type checker and inspection enforce most of the style. These are the rules no tool can check.

26. Write no comment that restates the code. Where a reason or a rule cannot be read from the code, say it in one short comment at the place it applies. Keep names short enough to say aloud.
27. When a name cannot carry a constraint, write a test whose name states it.
28. Keep history out of code. Issue numbers and "this used to" belong in the commit.
29. One job per function. A function that needs a section comment is two functions.
30. One implementation of one rule. Two callers that need different guarantees keep their own checks.
31. Name a yes-or-no function as the question it answers. Use verbs for functions and nouns for values.
32. An error message says what failed and what was being attempted, in words a person can act on.
33. A test names the break it catches. No test restates the code.
34. Fix the cause of a warning before silencing it. A silenced warning is narrow and for a confirmed false alarm only.
35. Attach desktop, phone, and dark-mode screenshots to each step's pull request when it changes a screen. Use the [fixture screenshot command](docs/ui.md#capture-a-screen).
