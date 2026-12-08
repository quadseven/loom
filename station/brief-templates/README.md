# Generic lane and brain briefs

These are the briefs that carry no fact about one deployment. A lane or brain
reads its generic brief together with the private facts the deployment keeps:

- A lane brief `station/brief-templates/<name>.md` is joined at the station with
  `<name>.facts.md` beside it when that file exists. The facts file holds the
  values that name a private system: the merge-gate install path, the hand-off
  repository, private issue refs and area-only instructions.
- A brain reads `station/brief-templates/LEAD.md` and the area conf
  `lead-<area>.lead` the station provides. The conf names the area, its goals,
  its live read paths and any area-only step; the generic brief names the loop
  they run in.
- The area doctor and architect briefs stay in the deployment because their
  rotation and area facts are inseparable from private repositories and live
  systems.

The deployment vendors these files at a pinned commit and proves the vendored
copy matches. A change here reaches a station only through that pin.
