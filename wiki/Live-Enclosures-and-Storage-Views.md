# Live enclosures and storage views

The runtime selector groups physical hardware and saved layouts by type. Check the type before treating an entry as a discovered chassis.

## Bay colours

A disk can be present even when its bay is blue and says **Unknown** or
**Health not reported**. Green means a source reported good health. For
example, a Linux disk may start blue and turn green when its SMART result
arrives. A pass cannot hide a controller or enclosure fault. A failed SMART
health check turns the bay red.

A timeout is different. Select the bay to see when the last result was read
and why the new read failed. A SMART pass older than an hour cannot keep a bay
green on its own.
The same rules apply to saved views, Storage Fabric and offline copies. An
offline copy shows the readings available when you saved it.

## Runtime categories

### Live Enclosure

A `Live Enclosure` is a chassis or backplane discovered from the host API, SSH SES data, or both. The available evidence depends on the platform and system configuration.

Live enclosures appear automatically when the host exposes them. You do not need to create a storage view to display discovered hardware.

### Saved Chassis View

A `Saved Chassis View` mirrors a live enclosure through a selected profile or layout. Use one when you want a curated view of discovered bays without replacing the live hardware view.

A saved chassis view is an overlay. It is not another physical enclosure.

### Virtual Storage View

A `Virtual Storage View` binds real disks to a layout that does not represent a live SES enclosure. Use virtual views for internal NVMe carriers, boot devices, SATADOM pairs, and other fixed-disk groups.

**Match drives by** decides which drives belong to the view:

- **Auto** and **Pool, then serial number**: every drive that matches a saved value.
- **Serial number**: every drive that matches a saved serial number, PCIe address or device name.
- **Pool**: every drive in the named pools. A view that names no pool uses its other values.

In every mode, drives follow the saved order: serial numbers first, then PCIe
addresses, device names and pools. If a drive with a saved serial number is missing,
its slot stays reserved and a warning names it. A new drive takes a single reserved slot.
If several slots are reserved, it takes the one whose saved PCIe address it has. Without
such an address they all stay reserved and a warning names the new drive, unless the new
drives fill every open slot: then they take the slots in order. For the address to count,
keep the saved serial numbers and PCIe addresses in the same order. Views in **Pool** mode
that name a pool don't reserve slots: the next drives move up.

On a Quantastor HA deployment, a virtual view can pin an HA node. Use this setting when an internal layout must resolve against a specific shared-SES member.

## Create saved and virtual views

Open Admin and select `Add Storage View`. Use this flow to create:

- a saved chassis layout for a live enclosure
- an internal NVMe carrier layout
- a SATADOM or boot-device group
- a manual group for fixed internal disks

Admin saves configuration-backed views and bindings. It does not create or emulate live hardware.

If two shown views name the same disk, the first one in the saved order shows it. A view that is disabled or hidden from the main page never takes a disk from a view that is shown.

For a `ses_enclosure` view, select the profile that should render the saved view. The view keeps its own `profile_id`, so it can remain on a layout such as `Generic Front 24` even when the live enclosure uses a different profile.

## Understand profiles and views

A profile defines enclosure geometry. It controls tray rows, latch placement, LED spacing, and row dividers.

The same profile geometry is used by:

- the live main UI
- saved chassis views
- the admin setup preview
- the profile builder preview
- the storage-view preview
- offline snapshots

When these screens use the same profile, their geometry should match.

The selector entries have separate roles:

- a `profile` defines how a chassis is drawn
- a `live enclosure` represents hardware discovered at runtime
- a `saved chassis view` presents discovered hardware through a saved profile-backed layout
- a `virtual storage view` groups disks that are not represented by a live enclosure backplane

## Example

A system can have all of these entries at once:

- one discovered 60-bay shelf
- one discovered 24-bay chassis
- one internal 4-disk NVMe carrier
- one boot SATADOM pair

The shelves appear under `Live Enclosures`. The NVMe carrier and SATADOM pair appear under `Virtual Storage Views`. If you add a saved `Front Bays` view for the 24-bay chassis, it appears under `Saved Chassis Views`; it does not represent a second chassis.

The `Saved Chassis Views` group appears only when at least one saved view exists.

## Related pages

- [[Visual Tour|Visual-Tour]]
- [[Architecture and Services|Architecture-and-Services]]
- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[Profiles and Custom Layouts|Profiles-and-Custom-Layouts]]
- [[Heat Map Mode|Heat-Map-Mode]]
