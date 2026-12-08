# Direction

This file is the current direction for launchplane-next, the rebuilt
Launchplane: an Odoo 20 product that replaces cbusillo/launchplane when the
rebuild is done. The Director's overall direction in `cbusillo/direction`
comes first. When an issue, milestone, or other document here disagrees with
this file, this file wins and the other source is corrected or closed. Issues
are a work list, not instructions.

## Purpose

Launchplane lets agents and people run each product's release work through
one API, and shows people what needs them. It does eight jobs, for every kind
of product (Odoo and plain websites), each through one code path:

1. **Build:** verify that a published image came from the product's own
   repository and commit. Launchplane never builds or supplies build inputs.
2. **Preview:** serve a pull request's build on its own preview lane.
3. **Deploy:** move a build onto the testing lane.
4. **Promote:** move an accepted build to production, with rollback.
   Update an overlay inside the product's LXC. After it passes its checks,
   take a snapshot, merge the changes into the base, and check the build on
   plain files before opening the site. Each product's database stays in
   its own LXC.
5. **Back up:** before every release, take a snapshot and a PBS backup of
   the product's LXC, and check both. The host runs the regular scheduled
   backups; Launchplane leaves them alone.
6. **Restore:**
   - Testing gets fresh data from the newest checked production backup,
     then is scrubbed and checked.
   - After a bad release, production runs the earlier build again on the
     data it has now. It never puts old data back. If the earlier build
     can't run on that data, stop and ask the Director.
   - Production data is never replaced with an old snapshot or backup
     unless the Director decides it.
7. **Merge:** land a ready change on the product's default branch.
8. **Decide:** record a Client's accept or reject of one exact build.

Each call says what it did, why it waits, and who acts next. A screen ships
for each job the API already does. Only the Director's rules decide who may
accept or merge.

Judge every change by one question: does this let a product be maintained
without anyone touching Launchplane, with less of Launchplane to keep?

## Stop Boundaries

An agent asks the Director before:

- changing a live product outside its Client's accepted release; a
  Director-started temporary hotfix is the one exception
- restoring or deleting a live product's data, or weakening a release backup
  check
- creating credentials that can reach a live system or a host, granting
  access, or changing who can merge or accept
- spending money or creating paid resources
- adding a job to the list above

Everything else is ordinary engineering and needs no ceremony, including
throwaway beds, testing and preview lanes nobody is using, and production
Launchplane's own releases, which ship on the Director's standing acceptance
after the full bed suite passes.

## Journey

A CM website change goes issue, pull request, preview, testing and
production through Launchplane's API on a throwaway lane in one pass: the
Client accepts the exact build, Launchplane takes and checks a snapshot and
a PBS backup, promotes, and nobody repairs anything by hand. Then the same pass works for
a plain website such as SellYourOutboard. Whatever blocks that journey is the next piece of work.

## Retired

- FastAPI, Alembic and the prototype service on port 8700
- Launchplane running backups inside a guest or shipping data to its own
  receiver; regular host backups belong to the host (Q45, Q47, Q48 on
  cbusillo/direction#194)
- product repositories calling Launchplane or supplying its build settings
- reviewer approval as a merge or completion gate

## Milestones

None here. This work runs under the overall direction's `Launchplane API
complete` milestone.
