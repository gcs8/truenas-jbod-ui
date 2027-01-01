# How this app is meant to behave

Read this before you write code, a review or an issue. It covers behaviour that is easy to break because the wrong version also looks sensible. `CONTRIBUTING.md` covers safety, testing and wording.

Each rule says where it comes from:

- **[M]** a decision by the maintainer.
- **[C]** what the code and tests do today.
- **[P]** proposed and not merged yet. Check the issue before you rely on it.

If you need a rule that isn't here, write it as your own proposal and say so. Don't state it as the design. If a rule turns out to be wrong, correct the issue text itself, not only a later comment.

## Bays and disks

- **The locate light belongs to the bay. [M]** It acts on the bay's own hardware position, whatever disk is assigned or reported there. A saved assignment never picks, moves or disables a light, except where the bay can't be read, has no other light and nothing contradicts the assignment. Lighting the bay is how a person finds out which disk is in it. (#1957)
- **Disk data belongs to the disk. [M]** Its readings and their history belong to the disk in every bay, shelf and system of the instance, with no "adopt this disk" step, and are never joined to a different identity. Today only a bay's History view follows a disk: over a new pool, partition, platform, bay or system if the serial number and the disk's own ID (LUN ID, WWN or EUI) stay the same. A serial number alone, a device name, a blank or local ID, or two bays of one enclosure with the same numbers at the same time join nothing (#2052). Bulk history, the heat map and the saved last SMART reading stay with the bay. [C]
- **The bay keeps** its assignment, its note and its events ("disk swapped here"). [C]
- **To decide whether a bay still holds the same disk, use only serial number, LUN ID and persistent ID. [C]** Names such as `da3` or `sdb`, bay numbers, models and a bay's SAS address aren't proof of a match: the next disk there gets the same ones. (#525) The maintainer's order for identifying a disk is serial number, then the drive's own SAS address, then other trusted IDs. [M] Placing disks in bays, counting disks and following history each use their own keys. Read that code before you change one, and don't unify them. If it isn't certain that two records are one disk, keep them apart. [M] (#987)
- **The stronger source wins, not the newest or the first. [C]** See `docs/INVENTORY_EVIDENCE_PRECEDENCE.md`.
- **A saved assignment that disagrees with the hardware gets a warning. [C]** Only a clear reading in that bay can replace a duplicate with a disk shown nowhere else on the shelf. No disk loses its last appearance. (#1957)
- **A bay has several numbers, and they aren't interchangeable. [C]** The internal slot, the printed number, the API slot and the SES element can all differ. Compare the bay IDs that are drawn, never a count or a range. (#382)
- **Two paths to one bay are normal, two different bays are a conflict. [C]** A matching bay number alone doesn't prove that two paths belong together. (#904)
- **An HA pair is separate systems that share disks. CORE with two HBAs is fault tolerant, not HA. [M]**
- **Hardware nobody has tested gets a drawing, and its bays are assigned by hand. [M]** (#1070)

## When something isn't known

- **Empty and unknown are different. [M]** "Empty" needs a source that looked. Read occupancy through `slot_occupancy` or `slotOccupancy`, never from `present`. [C]
- **A missing value is not zero and not healthy. [C]** Don't fill it from a source that answers a different question. (#676, #1249)
- **One failed source never takes the page away. [M]** Keep what the others gave, say what is missing, and show older readings with their date. If nothing could be read and nothing trusted is saved, answer 503; never draw an empty chassis.
- **A remote system that is down makes the app `degraded`, not `down`. [M]** `/healthz` stays 200, and a 503 is for local faults. (#429) Only the default system sets the overall status; the others are listed. (#783)
- **Disks without a recognised enclosure are still shown,** in a virtual one. [M]
- **History never treats an unread bay as a removed disk. [C]**
- **Limits exist to stop runaway input, far above real hardware. [M]** Say what was left out. (#1420)

## What the app may do

- **It observes. [M]** The only changes it makes on appliances are the locate light, the disk inventory sync, and the account and package setup that a person starts in Admin.
- **It works from discovered data on anyone's system. [M]** Nothing may depend on one lab's names, counts or models.
- **It goes easy on appliances. [M]** Batch commands and reuse sessions. Some controllers take one request at a time, so "read-only" doesn't mean "safe in parallel". [C] (#1772)
- **A locate press doesn't wait behind a running full refresh. [C]** Over SSH it uses its own short session; a Supermicro BMC reads the page data again first. (#926) Turning a light off skips the check for the appliance's sudo permission, so that lights don't get stuck on. Sign-in still applies. (#1655)
- **It states facts and doesn't give advice. [M]**
- **Agents with full control (planned) control this app only: [M]** its settings, backups, restarts and the lights, never the storage systems. (#1836)

## The pages

- **The drawing follows the real box, with one shared geometry on every page. [M]** All bays of a chassis have the same size.
- **Cards, boot devices and saved views are equal to chassis. [M]** They never show data from a chassis bay that has the same number. (#1166)
- **Nothing is selected at first, and clicking away goes back to the neutral view. [M]**
- **It is a desktop app. [M]** Narrow-window bugs are fixed as best effort. Don't design for phones.
- **Temperature colours come from the drive's own warning and critical limits,** or from fixed defaults for its type, never from the coolest and hottest bay on screen. [C] (#1103)
- **A refused write refuses that one request. [C]** It never locks the other controls on the page. (#460, #508) Storage Fabric still gets this wrong. (#1950)

## Setup and access

- **Setup, settings, backups and maintenance work through Admin. [M]** Don't add steps that need hand edits on an appliance, and don't work around Admin. Some documented exceptions stay: starting or upgrading the containers, acknowledging damaged history, and creating the local user on SCALE first. [C]
- **There is no login by default; extra security is opt-in. [M]** (#392) When sign-in is on, the main UI's pages can still be read, and every write needs it. Admin needs it for everything except health and metrics. [C]
- **Nobody has to know where a key is. [M]** Admin offers a list; typing a path stays as an advanced option. [C] One-time setup logins are never saved. [M]
- **Admin may add keys to an external secret store, [M]** and never changes or deletes anything there. (#1794, not built yet)
- **Setup grants all read permissions; write permissions sit behind one checkbox. [M]**
- **The main UI works without History and Admin,** including every edit with a pencil. [M]
- **Admin keeps running by default, and the auto-stop timer is opt-in. [M]** (#2051)
- **An upgrade is a new image. [M]** The app migrates its own data.
- **Only Admin may get the Docker socket. [C]**

## History and backups

- **Damaged history is kept and collection pauses. [M]** The app never carries on with an empty database. (#463)
- **A missing History isn't a first start. [C]** If earlier backups, History's own copies or files in its folder show that there was one, History collects into a new database, and History, Admin and health say that the earlier one is gone. Until someone restores it or starts over, backups of the new database don't count as History. A real first start shows nothing, and neither does a second copy of History in another folder. All of them use one rule, `find_loss`. Starting over is offered only where History then collects and can be backed up, and it never ends a pause for damage. (#2059)
- **There are two kinds of backup: small settings backups after a change, and scheduled full ones. [M]** History's own daily database copies are a safety net, not a third kind. [C]
- **Keys and certificates go into encrypted full backups only. [M]** New schedules in Admin include them. Existing schedules require opt-in. (#1966)
- **A backup may go only when enough newer ones in the same place contain everything it contains. [M]** (#1965) One of those is read back and compared first. [C] (#1188) When older copies stay for this reason, the Backups page says so. It isn't a health problem. The one-shot job uses the same rule and says it in its log and in a file beside its status file. (#2065)
- **History clean-up has two modes. [C]** A single-file history may prune without a backup after a limited wait, so that a full disk can't stop it. (#455) A segmented history always needs a recent successful full backup that contains history and hasn't been used for a clean-up before.
- **A restore checks the archive before it stops or changes anything, and rolls back if putting the files in place fails. [C]** A group that is missing from a backup never causes live data to be deleted.
- **There are no down-migrations. [M]** Going back means restoring the backup taken before the upgrade. (#416)
- **The user's own data gets no size limit without a strong reason. [M]**
- **Plain FTP is allowed and labelled as unencrypted. [M]** (#573)

## Often proposed, already answered

The numbers say where each answer comes from.

| Idea | Answer |
|---|---|
| Refuse a Refresh or a bay assignment while a background refresh runs | They join the running one. (#1140, #1142) |
| Retry a forced refresh, a save or a light automatically | Only plain reads retry. A late light can come on long after the press. (#1147) |
| Cache a finished answer to save time | Advice: only if system, shelf, disk identity and settings all still match. |
| Merge the per-platform bay loops, or steps that look alike | Advice, not a rule: they differ for a reason. Read the comments and tests first. |
| Raise a file-size limit in `tests/test_source_shape.py` | Move code out. Don't squeeze lines to fit. |
| Rebuild the public demo in an ordinary PR | Only for a release. (#572) |
| "Half the CI jobs were skipped" | The PR run already covers that commit. (#541) |
| Let Admin accept a blank number | It could switch off a safety timer without a word. (#782) |
| Tighten a rule | Lesson: check settings that people have already saved. (#903) |
| Fix one place | Lesson: look for the same code in the other two services. (#778) |
