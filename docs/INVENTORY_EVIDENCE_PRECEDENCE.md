# Inventory evidence precedence

The inventory service combines several observations of the same physical bay. It uses source strength, not collection order or timestamps, to resolve contradictions.

## SES source strength

`app/services/parsers.py` assigns these strengths from lowest to highest:

| Strength | Source | Typical evidence |
|---:|---|---|
| 0 | unknown | A value without source provenance |
| 10 | `sesutil_show` | Summary status and device name |
| 20 | `sg_ses_ec` | Enclosure-control status |
| 30 | `sesutil_map` | CORE slot-to-device mapping |
| 40 | `sg_ses_aes` | Additional-element status, occupancy, and SAS address |
| 40 | `sg_ses_join` | Joined SES element evidence |
| 50 | `enclosure_sysfs` | Kernel enclosure-driver slot-to-device binding |

BMC, StorCLI, appliance APIs, and vendor tools do not enter the SES merge at an invented strength. Their disk matches run through the platform correlation layer described below.

## Field rules

### Occupancy

- A stronger source replaces a weaker `present` value.
- A stronger empty result clears weaker device names and the derived `device_hint`.
- Equal-strength present-versus-empty evidence resolves to present and sets `presence_conflict=true`. This avoids hiding a possibly occupied bay while preserving the contradiction for operators and tests.
- A sourced `present` boolean is final for empty-slot gating. Weaker auxiliary fields such as `sas_address=0` or `no SAS device attached` cannot override `present=true` from `enclosure_sysfs`.
- If no sourced boolean exists, a zero SAS hint or `no SAS device attached` counts as empty only when the candidate also contains SES evidence.
- A presence conflict prevents the empty-slot gate from suppressing correlation.
- Evidence that decides nothing (a truncated AES descriptor, an Enclosure Status record with only a condition code such as `Critical` or `Unknown`, or a `sesutil show` row with no device name and no `Not installed` status) leaves `present` unknown in the inventory candidate. It is not empty evidence: a stored mapping still resolves, and a bay with neither occupancy nor a resolved disk reports state `unknown` (`unmapped` when its stored mapping finds no disk), not `empty` and not `fault`.
- Such a bay keeps the legacy `present=false` on the slot view and carries `presence_known=false` beside it (left out of the JSON when occupancy is known, so saved snapshots without it read as known). Consumers never read the legacy boolean alone: one reader, `slot_occupancy` in `app/models/domain.py` and `slotOccupancy` in `app/static/app.js`, answers present, empty or unknown, and `tests/test_ses_unknown_occupancy_consumers.py` keeps every other direct read of `present`, `occupied` or `presence_known` on a short allowlist with a reason. Through it: a status keyword such as `OK` does not make the bay occupied; history keeps the bay's last recorded occupancy and disk and writes no presence change for it; SMART alert evidence is kept per disk, so the disk last recorded in such a bay keeps its own failure and temperature until it is read again, and a disk in no configured scope drops out; mapping health counts the bay as unknown (a saved assignment there as not verifiable), whatever its locate or fault light says; storage-view runtime slots carry the same flag and their tiles say `Unknown`, not `Empty`; Storage Fabric shows `present: unknown`; retention accounting does not count a saved assignment there as a rendered disk; the restore preview says the current disk cannot be checked; and a bay-assignment save or clear checked against such a bay is refused with its own `mapping_disk_unverifiable` reason, never let through and never reported as a changed disk.
- A saved SES view bay that the backing snapshot has no row for, and a manual-only layout bay with no live disk behind it, are unknown too: the snapshot lists the live layout's bays, so a missing row was not read. An inventory-binding view's empty placeholder stays empty, because that view is filled from the complete list of disks the platform reports.
- A manual-only layout bay takes a saved serial, persistent ID or device name as a live disk only from a live bay read as holding a disk; an unread or empty bay naming it leaves the assignment unverifiable.
- A layout that names its bays by BMC number (`bmc-slot:N`) calls an unlisted bay empty only when the BMC web page returned the drive list of every RAID controller it counted. A clear "none" counts as complete too: HTTP 404, 405, 410 or 501 for the page or request, or an `IPMI` reply with a count of 0 or without the controller element, and without an error. The Redfish list, and on ESXi a configured StorCLI listing, must then be complete. After any other answer or failure the Redfish fallback adds drives but the open bays are unknown. On ESXi without a BMC, the StorCLI listing described below takes its place. A warning names the drives that fit no bay and no saved view. If there are any, each layout and each saved view is judged by its own bay numbers, and the BMC and the RAID card each by their own list: if such a drive has no number, or nothing its source lists fits here, the unlisted bays are unknown. They can still be assigned by hand if the list was complete. A layout without BMC numbers fills its bays in reported order, also with Redfish drives. Only if the BMC counted controllers in this reading and the read of one failed does it place no drive, and a warning names the drives left out. A controller that answers without a drive list holds back no drive, but the open bays are unknown and a warning says that the order isn't certain. Saved views filled by BMC number follow the same list, a number that only the RAID card lists is never empty there, and History skips an ESXi bay map with such a bay unread while the BMC is down. Nothing is remembered from earlier readings: if the BMC can't be read, or says it has no controllers, Redfish drives can take other bays than before, and History records them without their serial numbers. (#1979)
- On the ESXi RAID-card layout, and on a BMC-numbered layout without a BMC, an unlisted bay is empty only when every configured StorCLI drive listing answered successfully with at least one drive per controller. Each drive must have a unique enclosure and slot, and tables and per-drive entries must agree when both are present. The listing must also agree with any reported physical-drive count, drive table and per-enclosure drive counts, including those in a matching controller summary from the same refresh. A contradiction leaves unlisted bays unknown; observed drives stay present. Without independent coverage evidence, a consistent one-drive listing cannot be distinguished from a reply that silently omitted a drive.
- A platform that copies the SES candidate into its own slot status (Quantastor) copies occupancy as one decision: `present` together with `presence_source` and `presence_conflict`, and the SAS address with its source and conflict flag. It never re-infers occupancy from the weaker fields it kept, and a disk lookup that finds nothing does not turn undecided SES occupancy into an empty bay.

### Device names

- A stronger source replaces weaker names.
- Equal-strength names are combined without duplicates and sorted by case-insensitive natural device order, so merge input order cannot choose the first disk match.
- Device names from `enclosure_sysfs` outrank AES, join, `sesutil map`, EC, and `sesutil show` evidence.

### SES element and slot coordinates

- EC `Element N descriptor` values are type-local individual-element coordinates. AES evidence is merged with EC by `(ses_device, element_id)`, not by the device slot number.
- For the required first Device Slot/Array Device Slot type header, AES `eiioe=1` includes the Enclosure Status overall element. The parser subtracts that one-element offset before correlating with EC or exposing the element control coordinate. `eiioe=0` remains unchanged.
- The AES `device slot number` remains the physical bay coordinate and the `--dev-slot-num` control target after EC metadata is merged.
- Invalid AES descriptors carry no device slot number. They are mapped only when every valid AES descriptor proves one consistent element-to-device-slot offset and the translated empty bays do not collide; otherwise they remain unmapped element evidence instead of borrowing a neighbouring bay.
- The kernel enclosure-driver `slot` attribute is a device slot number. `enclosure_sysfs` device bindings are applied after the SES pages are merged and only to bays whose slot number came from an AES/join `device slot number`. Bays keyed by an EC element index, by translated invalid-descriptor evidence, or by `SlotNN` descriptor text take no sysfs hint, so an EC-only enclosure reports no device names rather than a neighbouring bay's disk; the dropped bindings surface as one warning per sg device ("Kernel enclosure bindings for /dev/sgN could not be placed: ..."). `SlotNN` text is excluded because no checked-in capture shows it equals the device slot number (the MD1280 join captures carry no `SlotNN` descriptors); a vendor whose `SlotNN` is shown to match could be admitted by adding `ses_description` to `SYSFS_JOINABLE_SLOT_NUMBER_SOURCES`.
- One or two AES element descriptors may describe a bounded dual-path bay and are merged under the existing evidence rules. More than two distinct elements reporting one device slot number is degraded/systemic numbering evidence. Every affected element is preserved as unmapped evidence with a warning; none is silently collapsed into a physical bay.

### SAS addresses

- A stronger source replaces a weaker address.
- Equal-strength, nonzero addresses from independent enclosure evidence are treated as contradictory. Correlation clears the address and sets `sas_address_conflict=true` rather than choosing an input-order winner.
- Up to two descriptors for one bay inside one AES report represent a bounded dual-path shape. The parser keeps the first nonzero path address, while still allowing a later valid path to replace an earlier zero or absent value.

### Stored manual mappings

A live SES empty result is checked before a stored manual mapping. The mapping remains in the mapping store, but the slot renders empty, omits the mapping's disk identity, reports `mapping_source="ses-empty"`, and includes a stale-mapping annotation. An operator can then inspect or recalibrate the preserved mapping.

The order below gives the starting picture. On CORE, SCALE, Linux and QuantaStor, a saved serial can give way to a single different disk that the bay itself identifies. Its serial must identify one record, with no other placement or clear reading elsewhere on this shelf. The original record must still be shown in an unchanged bay. A bare slot number, device name without a serial, or similar spelling alone cannot make that change. Conflicting readings count only in their own bay. A manual-only layout keeps its assignments.

A warning names the disagreement even when the picture stays the same. ESXi and BMC keep their existing order and flag notes saved for another disk. The editor keeps the saved fields. SMART and History use the disk shown, while bay events, notes and lights stay with the bay. The summary says when a disk is shown more than once, or when a bay of this shelf reports a disk that no bay shows. Disks in other shelves or without a bay are normal and don't count.

## Disk-resolution order and labels

The platform correlation layer stops at the first usable match in this order:

| Order | Evidence | `mapping_source` |
|---:|---|---|
| 1 | Authoritative live SES empty evidence | `ses-empty` |
| 2 | Stored mapping matched by serial, GPTID, or device | The mapping's source, normally `manual` |
| 3 | Quantastor SAS-address match | `sas-address` |
| 4 | Exact appliance API enclosure and slot | `api-slot` |
| 5 | Kernel enclosure binding | `enclosure-sysfs` |
| 6 | Other SES device name | `device-name` |
| 7 | Unscoped appliance API slot fallback | `api-slot-fallback` |
| 8 | Device, serial, or GPTID hint | `device-hint`, `serial-hint`, or `gptid-hint` |
| 9 | General SAS-address match | `sas-address` |
| 10 | Parsed SES slot-to-device map | `ses-slot-map` |
| 11 | No disk match | `unknown` |

Platform builders can supply a more specific direct source when they resolve a disk before this shared sequence. Current values include `storcli-slot`, `bmc-slot`, and `ubntstorage`.

On ESXi, a bay whose layout names a BMC number (`bmc-slot:N`) takes only drive N of the RAID card or the BMC, or the disk of a saved assignment. The layout's own bay number is used only for a bay without a BMC number, and only if no other bay names that number.

A name that two different drives claim finds neither of them. Two records are one drive if they share a serial number, a LUN ID or a persistent ID, or if one host gives them the same device name and nothing contradicts that. Two paths, two nodes or a repeated row therefore do not dispute a bay. The name of the disk itself outranks a name it only borrows, such as another path's or a neighboring LUN ID. If two disks share a saved serial number, the bay uses the one it reads itself. If two rows put different disks in one bay, or the rows of one disk name several bays, the disk is left out and the bay is unknown, not empty. On QuantaStor, a row with the disk's serial number or LUN ID outranks a row that names only its QuantaStor ID. On UniFi, a saved assignment settles which of several bays holds the disk.

The resolver does not use newest-wins behavior. Input ordering only has meaning for duplicate path descriptors within one AES report, as described above.
