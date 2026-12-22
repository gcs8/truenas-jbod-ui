# How this app is meant to behave

Read this before you write code, a review or an issue. It covers behaviour that is easy to break because the wrong version also looks sensible. `CONTRIBUTING.md` covers safety, testing and wording.

Each rule says where it comes from:

- **[M]** a decision by the maintainer.
- **[C]** what the code and tests do today.
- **[P]** proposed and not merged yet. Check the issue before you rely on it.

If you need a rule that isn't here, write it as your own proposal and say so. Don't state it as the design. If a rule turns out to be wrong, correct the issue text itself, not only a later comment.

## Bays and disks

- **The locate light belongs to the bay. [M]** It acts on the bay's own hardware position, whatever disk is assigned or reported there. A saved assignment never picks, moves or disables a light. Lighting the bay is how a person finds out which disk is in it. (#1957; known bug: #2048)
- **Disk data belongs to the disk. [M]** SMART readings and their history follow a disk to another bay, shelf or system in the same instance, with no "adopt this disk" step. The match needs a serial number and a persistent ID; without both, readings stay with the bay where they were taken. [C] History is never joined to a different identity. [M]
- **The bay keeps** its assignment, its note, its light and its events ("disk swapped here"). [C]
- **Only serial number, LUN ID and persistent ID (GPTID, WWN, EUI) identify a disk. [C]** Names such as `da3`, `sdb` or `dm-4`, bay numbers, models and a bay's SAS address don't: the next disk in that bay gets the same ones. (#525, #930) If it isn't certain that two records are one disk, keep them apart. [M] (#987)
- **The stronger source wins, not the newest or the first. [C]** See `docs/INVENTORY_EVIDENCE_PRECEDENCE.md`.
- **A saved assignment that the hardware contradicts is shown as a dispute. [P]** The bay shows the disk that the hardware clearly names, with that disk's own data, and a warning names the saved one. If the hardware doesn't clearly name one disk, the bay is unknown. (#1957)
- **A bay has several numbers, and they aren't interchangeable. [C]** The internal slot, the printed number, the API slot and the SES element can all differ. Compare the bay IDs that are drawn, never a count or a range. (#382)
- **Two paths to one bay are normal. Two different bays are a conflict. [C]** (#904)
- **An HA pair is separate systems that share disks. CORE with two HBAs is fault tolerant, not HA. [M]**
- **Hardware nobody has tested gets a drawing, and its bays are assigned by hand. [M]** (#1070)

## When something isn't known

- **Empty and unknown are different. [M]** "Empty" needs a source that looked. Read occupancy through `slot_occupancy` or `slotOccupancy`, never from `present`. [C]
- **A missing value is not zero and not healthy. [C]** Don't fill it from a source that answers a different question. (#676, #1249)
- **One failed source never takes the page away. [M]** Keep what the others gave, say what is missing, and show older readings with their date.
- **A remote system that is down makes the app `degraded`, not `down`. [M]** `/healthz` stays 200. A 503 is for local faults. (#429)
- **Disks without a recognised enclosure are still shown,** in a virtual one. [M]
- **History never treats an unread bay as a removed disk. [C]**
- **Limits exist to stop runaway input, far above real hardware. [M]** Say what was left out. (#1420)

## What the app may do

- **It observes. [M]** The only changes it makes on appliances are the locate light, the disk inventory sync, and the account and package setup that a person starts in Admin.
- **It works from discovered data on anyone's system. [M]** Nothing may depend on one lab's names, counts or models.
- **It goes easy on appliances. [M]** Batch commands, reuse sessions, and never overlap reads on a controller that takes one request at a time. "Read-only" doesn't mean "safe in parallel". (#1772)
- **It states facts and doesn't give advice. [M]**

## The pages

- **The drawing follows the real box, with one shared geometry on every page. [M]** All bays of a chassis have the same size.
- **Cards, boot devices and saved views are equal to chassis. [M]** They never show data from a chassis bay that has the same number. (#1166)
- **Nothing is selected at first, and clicking away goes back to the neutral view. [M]**
- **It is a desktop app. [M]** Fix narrow-window bugs, but don't design for phones.
- **Temperature colours use fixed bands,** not the coolest and hottest bay on screen. [C] (#1103, #1652)

## Setup and access

- **Every operator step works through Admin. [M]** No step may need hand edits on an appliance or a command on the server.
- **There is no login by default; extra security is opt-in. [M]** When sign-in is on, reading stays open and every write needs it. (#392, #447)
- **Nobody types the path of a key. [M]** Admin offers a list. One-time setup logins are never saved.
- **Setup grants all read permissions; write permissions sit behind one checkbox. [M]**
- **The main UI works without History and Admin,** including every edit with a pencil. [M]
- **An upgrade is a new image. [M]** The app migrates its own data.
- **Only Admin may get the Docker socket. [C]**

## History and backups

- **Damaged history is kept and collection pauses. [M]** The app never carries on with an empty database. (#463)
- **There are two kinds of backup: small settings backups after a change, and scheduled full ones. [M]**
- **Before a scheduled clean-up deletes a backup, it reads a kept copy back and compares it. [C]** (#1188) A stricter rule is on its way: a copy may go only when enough newer ones contain everything it contains. [P] (#1965)
- **History clean-up has two modes. [C]** A single-file history may prune without a backup after a limited wait, so that a full disk can't stop it. A segmented history always needs a recent verified full backup. (#455)
- **A restore checks everything before it stops or changes anything. [C]** A group that is missing from a backup never causes live data to be deleted.
- **There are no down-migrations. [M]** Going back means restoring the backup taken before the upgrade. (#416)
- **The user's own data gets no size limit without a strong reason. [M]**
- **Plain FTP is allowed and labelled as unencrypted. [M]** (#573)

## Often proposed, already answered

| Idea | Answer |
|---|---|
| Refuse a Refresh or a save while a refresh is running | They join the running one. (#1140, #1142) |
| Retry a forced refresh, a save or a light automatically | Only plain reads retry. A late light can come on long after the press. (#1121) |
| Cache a finished answer to save time | Only if system, shelf, disk identity and settings all still match. |
| Merge the per-platform bay loops, or steps that look alike | They differ for a reason. Read the comments and tests first. |
| Raise a file-size limit in `tests/test_source_shape.py` | Move code out. Don't squeeze lines to fit. |
| Rebuild the public demo in an ordinary PR | Only for a release. (#572) |
| "Half the CI jobs were skipped" | The PR run already covers that commit. (#541) |
| Let Admin accept a blank number | It could switch off a safety timer without a word. (#782) |
| Tighten a rule | Check settings that people have already saved. (#903) |
| Fix one place | Look for the same code in the other two services. (#778) |
