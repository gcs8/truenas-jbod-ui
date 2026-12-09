from __future__ import annotations

from functools import lru_cache

from app.config import EnclosureProfileConfig, Settings, SystemConfig
from app.models.domain import EnclosureOption, EnclosureProfileView

MAX_PROFILE_REFERENCE_WARNINGS = 50
MAX_PROFILE_REFERENCE_IDENTIFIER_LENGTH = 128

CORE_CSE_946_PROFILE_ID = "supermicro-cse-946-top-60"
CORE_CSE_946_SLOT_COUNT = 60
DELL_MD1280_PROFILE_ID = "dell-md1280-drawer-84"
DELL_MD1280_DRAWER_TOP_PROFILE_ID = "dell-md1280-drawer-top-42"
DELL_MD1280_DRAWER_BOTTOM_PROFILE_ID = "dell-md1280-drawer-bottom-42"
SCALE_SSG_FRONT_24_PROFILE_ID = "supermicro-ssg-6048r-front-24"
SCALE_SSG_REAR_12_PROFILE_ID = "supermicro-ssg-6048r-rear-12"
LINUX_GPU_SERVER_NVME_PROFILE_ID = "supermicro-sys-2029gp-tr-right-nvme-2"
QUANTASTOR_SSG_SHARED_24_PROFILE_ID = "supermicro-ssg-2028r-shared-front-24"
ESXI_AOC_SLG4_2H8M2_PROFILE_ID = "supermicro-aoc-slg4-2h8m2"
SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID = "supermicro-fat-twin-front-6"
SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID = "supermicro-fat-twin-rear-2"
UNIFI_UNVR_FRONT_4_PROFILE_ID = "ubiquiti-unvr-front-4"
UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID = "ubiquiti-unvr-pro-front-7"
UNIFI_UNVR_G2_FRONT_4_PROFILE_ID = "ubiquiti-unvr-g2-front-4"
UNIFI_UNVR_G2_PRO_FRONT_8_PROFILE_ID = "ubiquiti-unvr-g2-pro-front-8"
UNIFI_ENVR_FRONT_16_PROFILE_ID = "ubiquiti-envr-front-16"
UNIFI_ENVR_CORE_FRONT_16_PROFILE_ID = "ubiquiti-envr-core-front-16"
# UniFi models drawn from product renders whose bay order has not been checked
# on real hardware (#1068). They carry the face, the layout and the chassis
# numbers only: no slot hints and no automatic placement, so every disk is
# assigned to a bay by hand, exactly like a generic chassis.
UNIFI_LAYOUT_ONLY_PROFILE_IDS = frozenset({
    UNIFI_UNVR_G2_FRONT_4_PROFILE_ID,
    UNIFI_UNVR_G2_PRO_FRONT_8_PROFILE_ID,
    UNIFI_ENVR_FRONT_16_PROFILE_ID,
    UNIFI_ENVR_CORE_FRONT_16_PROFILE_ID,
})
UNIFI_LAYOUT_ONLY_NOTE = "Layout only: bay-to-disk mapping is manual until validated on real hardware."
GENERIC_FRONT_24_1X24_PROFILE_ID = "generic-front-24-1x24"
GENERIC_FRONT_12_3X4_PROFILE_ID = "generic-front-12-3x4"
GENERIC_TOP_60_4X15_PROFILE_ID = "generic-top-60-4x15"
GENERIC_FRONT_60_5X12_PROFILE_ID = "generic-front-60-5x12"
GENERIC_FRONT_84_6X14_PROFILE_ID = "generic-front-84-6x14"
GENERIC_FRONT_102_8X14_PROFILE_ID = "generic-front-102-8x14"
GENERIC_FRONT_106_8X14_PROFILE_ID = "generic-front-106-8x14"

def sparse_slot_layout(
    rows: int,
    columns: int,
    *,
    starting_slot: int = 0,
    excluded_cells: set[tuple[int, int]] | None = None,
) -> list[list[int | None]]:
    layout_rows: list[list[int | None]] = [[None for _ in range(columns)] for _ in range(rows)]
    next_slot = starting_slot
    excluded = excluded_cells or set()
    for row_index in reversed(range(rows)):
        for column_index in range(columns):
            if (row_index, column_index) in excluded:
                continue
            layout_rows[row_index][column_index] = next_slot
            next_slot += 1
    return layout_rows


def merge_slot_layout_sections(*sections: list[list[int | None]]) -> list[list[int | None]]:
    if not sections:
        return []
    row_count = len(sections[0])
    merged: list[list[int | None]] = []
    for row_index in range(row_count):
        row: list[int | None] = []
        for section in sections:
            row.extend(section[row_index])
        merged.append(row)
    return merged


def default_slot_layout(rows: int, columns: int, slot_count: int) -> list[list[int | None]]:
    full_layout = sparse_slot_layout(rows, columns)
    return [
        [slot if slot is not None and slot < slot_count else None for slot in row]
        for row in full_layout
    ]


# Enclosures whose inferred profile offers per-drawer sub-views: the base
# enclosure option keeps the whole-shelf profile and the selector gains one
# additional option per entry, so the operator can toggle between drawers.
ENCLOSURE_SUB_VIEW_PROFILE_IDS: dict[str, list[str]] = {
    DELL_MD1280_PROFILE_ID: [
        DELL_MD1280_DRAWER_TOP_PROFILE_ID,
        DELL_MD1280_DRAWER_BOTTOM_PROFILE_ID,
    ],
}


def dell_md1280_top_drawer_slot_layout() -> list[list[int | None]]:
    """Top drawer only: chassis bays 1-42, front row at the pull edge."""

    return [
        list(range(28, 42)),
        list(range(14, 28)),
        list(range(0, 14)),
    ]


def dell_md1280_bottom_drawer_slot_layout() -> list[list[int | None]]:
    """Bottom drawer only: chassis bays 43-84, front row at the pull edge."""

    return [
        list(range(70, 84)),
        list(range(56, 70)),
        list(range(42, 56)),
    ]


def dell_md1280_drawer_slot_layout() -> list[list[int | None]]:
    """
    Stacked drawer view matching the physical chassis (deployment manual
    Figure 6): the top drawer holds chassis bays 1-42 and the bottom drawer
    43-84, each a band of three 14-bay rows with the front row at the
    drawer-pull edge. (Dell's own docs disagree about drawer NAMES - the
    body text calls the top drawer "drawer 0" while both figures label it
    "drawer 1" - so the profile speaks in bay ranges and positions only.)
    """

    return [
        list(range(28, 42)),
        list(range(14, 28)),
        list(range(0, 14)),
        list(range(70, 84)),
        list(range(56, 70)),
        list(range(42, 56)),
    ]


@lru_cache(maxsize=1)
def _cached_built_in_profiles() -> tuple[EnclosureProfileConfig, ...]:
    return tuple(_build_built_in_profiles())


def _built_in_profiles() -> list[EnclosureProfileConfig]:
    return list(_cached_built_in_profiles())


def _build_built_in_profiles() -> list[EnclosureProfileConfig]:
    return [
        EnclosureProfileConfig(
            id=CORE_CSE_946_PROFILE_ID,
            label="Supermicro CSE-946 Top",
            eyebrow="Supermicro CSE-946",
            summary="Top of the chassis, 60 bays, seen from above with the front at the bottom.",
            panel_title="Enclosure Top",
            edge_label="System front / latch edge",
            face_style="top-loader",
            latch_edge="bottom",
            bay_size="3.5",
            rows=4,
            columns=15,
            slot_layout=[
                list(range(45, 60)),
                list(range(30, 45)),
                list(range(15, 30)),
                list(range(0, 15)),
            ],
            row_groups=[6, 6, 3],
        ),
        EnclosureProfileConfig(
            id=DELL_MD1280_PROFILE_ID,
            label="Dell MD1280 84 Bay",
            eyebrow="Dell MD1280 (Xyratex 5U84)",
            # Slot mapping comes from the Linux enclosure driver because this
            # shelf's AES pages cannot identify SATA drives per bay.
            summary=(
                "Both drawers, bays 1-84; the top drawer holds 1-42 and the "
                "bottom drawer 43-84. Bay numbers match the chassis labels."
            ),
            panel_title="Both Drawers (Top View)",
            edge_label="Drawer fronts / pull edge",
            face_style="drawer",
            latch_edge="bottom",
            bay_size="3.5",
            rows=6,
            columns=14,
            slot_layout=dell_md1280_drawer_slot_layout(),
            row_groups=[3, 3],
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=DELL_MD1280_DRAWER_TOP_PROFILE_ID,
            label="Dell MD1280 Drawer 1-42 (Top)",
            eyebrow="Dell MD1280",
            summary="Top drawer, bays 1-42. Bay numbers match the chassis labels.",
            panel_title="Top Drawer",
            edge_label="Drawer front / pull edge",
            face_style="drawer",
            latch_edge="bottom",
            bay_size="3.5",
            rows=3,
            columns=14,
            slot_layout=dell_md1280_top_drawer_slot_layout(),
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=DELL_MD1280_DRAWER_BOTTOM_PROFILE_ID,
            label="Dell MD1280 Drawer 43-84 (Bottom)",
            eyebrow="Dell MD1280",
            summary="Bottom drawer, bays 43-84. Bay numbers match the chassis labels.",
            panel_title="Bottom Drawer",
            edge_label="Drawer front / pull edge",
            face_style="drawer",
            latch_edge="bottom",
            bay_size="3.5",
            rows=3,
            columns=14,
            slot_layout=dell_md1280_bottom_drawer_slot_layout(),
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=SCALE_SSG_FRONT_24_PROFILE_ID,
            label="Supermicro SSG-6048R Front 24",
            eyebrow="Supermicro SSG-6048R",
            summary="Front of the chassis, 24 bays.",
            panel_title="Front 24 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="right",
            bay_size="3.5",
            rows=6,
            columns=4,
            slot_layout=[
                [5, 11, 17, 23],
                [4, 10, 16, 22],
                [3, 9, 15, 21],
                [2, 8, 14, 20],
                [1, 7, 13, 19],
                [0, 6, 12, 18],
            ],
        ),
        EnclosureProfileConfig(
            id=SCALE_SSG_REAR_12_PROFILE_ID,
            label="Supermicro SSG-6048R Rear 12",
            eyebrow="Supermicro SSG-6048R",
            summary="Rear of the chassis, 12 bays.",
            panel_title="Rear 12 Bay",
            edge_label="Rear of chassis",
            face_style="rear-drive",
            latch_edge="right",
            bay_size="3.5",
            rows=3,
            columns=4,
            slot_layout=[
                [2, 5, 8, 11],
                [1, 4, 7, 10],
                [0, 3, 6, 9],
            ],
        ),
        EnclosureProfileConfig(
            id=LINUX_GPU_SERVER_NVME_PROFILE_ID,
            label="Supermicro SYS-2029GP-TR Right NVMe 2",
            eyebrow="Supermicro SYS-2029GP-TR",
            summary="The two NVMe bays on the right side of the chassis.",
            panel_title="Right NVMe 2",
            edge_label="Rear of chassis",
            face_style="rear-drive",
            latch_edge="bottom",
            bay_size="2.5",
            rows=1,
            columns=2,
            slot_layout=[
                [0, 1],
            ],
            slot_hints={
                0: ["nvme0", "10000:01:00.0"],
                1: ["nvme1", "10000:02:00.0"],
            },
        ),
        EnclosureProfileConfig(
            id=UNIFI_UNVR_FRONT_4_PROFILE_ID,
            label="Ubiquiti UniFi UNVR Front 4",
            eyebrow="Ubiquiti UniFi UNVR",
            summary="Front of the chassis, 4 bays, numbered 1-4 as printed on the chassis.",
            panel_title="Front 4 Bay",
            edge_label="Front of chassis",
            face_style="unifi-drive",
            face_variant="unvr",
            latch_edge="bottom",
            bay_size="3.5",
            rows=1,
            columns=4,
            slot_layout=[
                [0, 1, 2, 3],
            ],
            slot_hints={
                0: ["0:0:0:0"],
                1: ["2:0:0:0"],
                2: ["4:0:0:0"],
                3: ["6:0:0:0"],
            },
            # The chassis and UniFi OS number the bays 1-4; slot indices stay
            # 0-based, so saved mappings and history keep their keys.
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID,
            label="Ubiquiti UniFi UNVR Pro Front 7",
            eyebrow="Ubiquiti UniFi UNVR Pro",
            summary="Front of the chassis, 7 bays: 1-3 on the top row beside the touchscreen and ports, 4-7 below.",
            panel_title="Front 7 Bay",
            edge_label="Front of chassis",
            face_style="unifi-drive",
            face_variant="unvr-pro",
            latch_edge="bottom",
            bay_size="3.5",
            rows=2,
            columns=4,
            slot_layout=[
                [0, 1, 2, None],
                [3, 4, 5, 6],
            ],
            slot_hints={
                # On the validated UNVR Pro test unit, the two installed disks were
                # reported by the UniFi UI as HDD 1 / HDD 2 in bays 1 and 2, while
                # Linux exposed them as HCTL 7:0:0:0 and 5:0:0:0 respectively.
                0: ["7:0:0:0"],
                1: ["5:0:0:0"],
            },
            # Bays print 1-7 on the chassis; slot indices are unchanged.
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=UNIFI_UNVR_G2_FRONT_4_PROFILE_ID,
            label="Ubiquiti UniFi UNVR-G2 Front 4",
            eyebrow="Ubiquiti UniFi UNVR-G2",
            summary=f"Front of the chassis, 4 bays, numbered 1-4 as printed on the chassis. {UNIFI_LAYOUT_ONLY_NOTE}",
            panel_title="Front 4 Bay",
            edge_label="Front of chassis",
            face_style="unifi-drive",
            face_variant="unvr-g2",
            manual_mapping_only=True,
            latch_edge="bottom",
            bay_size="3.5",
            rows=1,
            columns=4,
            slot_layout=[
                [0, 1, 2, 3],
            ],
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=UNIFI_UNVR_G2_PRO_FRONT_8_PROFILE_ID,
            label="Ubiquiti UniFi UNVR-G2-Pro Front 8",
            eyebrow="Ubiquiti UniFi UNVR-G2-Pro",
            summary=(
                "Front of the chassis, 8 bays: 1-4 on the top row over 5-8, as the strip between the rows prints. "
                f"{UNIFI_LAYOUT_ONLY_NOTE}"
            ),
            panel_title="Front 8 Bay",
            edge_label="Front of chassis",
            face_style="unifi-drive",
            face_variant="unvr-g2-pro",
            manual_mapping_only=True,
            latch_edge="bottom",
            bay_size="3.5",
            rows=2,
            columns=4,
            slot_layout=[
                [0, 1, 2, 3],
                [4, 5, 6, 7],
            ],
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=UNIFI_ENVR_FRONT_16_PROFILE_ID,
            label="Ubiquiti UniFi Enterprise NVR Front 16",
            eyebrow="Ubiquiti UniFi Enterprise NVR",
            summary=(
                "Front of the chassis, 16 bays in four rows: 1-4 on top down to 13-16, as the column strips print. "
                f"{UNIFI_LAYOUT_ONLY_NOTE}"
            ),
            panel_title="Front 16 Bay",
            edge_label="Front of chassis",
            face_style="unifi-drive",
            face_variant="envr",
            manual_mapping_only=True,
            latch_edge="bottom",
            bay_size="3.5",
            rows=4,
            columns=4,
            slot_layout=[
                [0, 1, 2, 3],
                [4, 5, 6, 7],
                [8, 9, 10, 11],
                [12, 13, 14, 15],
            ],
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=UNIFI_ENVR_CORE_FRONT_16_PROFILE_ID,
            label="Ubiquiti UniFi Enterprise NVR Core Front 16",
            eyebrow="Ubiquiti UniFi Enterprise NVR Core",
            summary=(
                "Front of the chassis, 16 bays in four rows: 1-4 on top down to 13-16, as the column strips print. "
                f"{UNIFI_LAYOUT_ONLY_NOTE}"
            ),
            panel_title="Front 16 Bay",
            edge_label="Front of chassis",
            face_style="unifi-drive",
            face_variant="envr-core",
            manual_mapping_only=True,
            latch_edge="bottom",
            bay_size="3.5",
            rows=4,
            columns=4,
            slot_layout=[
                [0, 1, 2, 3],
                [4, 5, 6, 7],
                [8, 9, 10, 11],
                [12, 13, 14, 15],
            ],
            slot_number_base=1,
        ),
        EnclosureProfileConfig(
            id=QUANTASTOR_SSG_SHARED_24_PROFILE_ID,
            label="Supermicro SSG-2028R Shared Front 24",
            eyebrow="Supermicro SSG-2028R",
            summary="Front of the chassis, 24 bays shared by both nodes.",
            panel_title="Shared Front 24",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="top",
            bay_size="2.5",
            rows=1,
            columns=24,
            slot_layout=[
                list(range(24)),
            ],
        ),
        EnclosureProfileConfig(
            id=ESXI_AOC_SLG4_2H8M2_PROFILE_ID,
            label="Supermicro AOC-SLG4-2H8M2",
            eyebrow="Supermicro AOC-SLG4-2H8M2",
            summary="The two M.2 slots on the RAID card. View only; no locate lights.",
            panel_title="AOC-SLG4-2H8M2",
            edge_label="PCIe edge / M.2 RAID card",
            face_style="nvme-carrier",
            latch_edge="bottom",
            bay_size="2.5",
            rows=2,
            columns=1,
            slot_layout=[
                [1],
                [0],
            ],
            slot_hints={
                0: ["13:0", "C0 x4", "0(path0)"],
                1: ["13:1", "C1 x4", "1(path0)"],
            },
        ),
        EnclosureProfileConfig(
            id=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
            label="Supermicro FatTwin Front 6",
            eyebrow="Supermicro FatTwin",
            # Bays are matched through BMC slot numbers on the onboard Broadcom
            # 3108 storage path; numbering runs bottom-up, then left to right.
            summary="Front of the node, 6 bays, numbered bottom to top, then left to right.",
            panel_title="Front 6 Bay",
            edge_label="Front of node",
            face_style="front-drive",
            latch_edge="right",
            bay_size="3.5",
            rows=3,
            columns=2,
            # Supermicro front-drive chassis have consistently matched a
            # bottom-up, then left-to-right column ordering in the hardware
            # we have validated so far, so future first-pass Supermicro faces
            # should start from that assumption unless live discovery proves
            # otherwise.
            slot_layout=[
                [2, 5],
                [1, 4],
                [0, 3],
            ],
            slot_hints={
                0: ["bmc-slot:0"],
                1: ["bmc-slot:1"],
                2: ["bmc-slot:2"],
                3: ["bmc-slot:3"],
                4: ["bmc-slot:4"],
                5: ["bmc-slot:5"],
            },
        ),
        EnclosureProfileConfig(
            id=SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID,
            label="Supermicro FatTwin Rear 2",
            eyebrow="Supermicro FatTwin",
            # The rear carrier uses its own BMC slot numbers outside the front
            # six-bay range; bay 1 sits above bay 0.
            summary="Rear of the node, 2 stacked bays.",
            panel_title="Rear 2 Bay",
            edge_label="Rear of node",
            face_style="rear-drive",
            latch_edge="right",
            bay_size="3.5",
            rows=2,
            columns=1,
            slot_layout=[
                [1],
                [0],
            ],
            slot_hints={
                0: ["bmc-slot:6"],
                1: ["bmc-slot:7"],
            },
        ),
        EnclosureProfileConfig(
            id=GENERIC_FRONT_24_1X24_PROFILE_ID,
            label="Generic Front 24",
            eyebrow="Generic 24-bay chassis",
            summary="Front of the chassis, 24 bays in one row, left to right.",
            panel_title="Front 24 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="top",
            bay_size="2.5",
            rows=1,
            columns=24,
            slot_layout=default_slot_layout(1, 24, 24),
        ),
        EnclosureProfileConfig(
            id=GENERIC_FRONT_12_3X4_PROFILE_ID,
            label="Generic Front 12",
            eyebrow="Generic 12-bay chassis",
            summary="Front of the chassis, 12 bays in 3 rows of 4.",
            panel_title="Front 12 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="right",
            bay_size="3.5",
            rows=3,
            columns=4,
            slot_layout=default_slot_layout(3, 4, 12),
        ),
        EnclosureProfileConfig(
            id=GENERIC_TOP_60_4X15_PROFILE_ID,
            label="Generic Top 60",
            eyebrow="Generic 60-bay top loader",
            summary="Top of the chassis, 60 bays in 4 rows of 15.",
            panel_title="Top 60 Bay",
            edge_label="System front / latch edge",
            face_style="top-loader",
            latch_edge="bottom",
            bay_size="3.5",
            rows=4,
            columns=15,
            slot_layout=default_slot_layout(4, 15, 60),
        ),
        EnclosureProfileConfig(
            id=GENERIC_FRONT_60_5X12_PROFILE_ID,
            label="Generic Front 60",
            eyebrow="Generic 60-bay shelf",
            summary="Front of the shelf, 60 bays in 5 rows of 12.",
            panel_title="Front 60 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="top",
            bay_size="3.5",
            rows=5,
            columns=12,
            slot_layout=default_slot_layout(5, 12, 60),
        ),
        EnclosureProfileConfig(
            id=GENERIC_FRONT_84_6X14_PROFILE_ID,
            label="Generic Front 84",
            eyebrow="Generic 84-bay shelf",
            summary="Front of the shelf, 84 bays in 6 rows of 14.",
            panel_title="Front 84 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="top",
            bay_size="3.5",
            rows=6,
            columns=14,
            slot_layout=default_slot_layout(6, 14, 84),
        ),
        EnclosureProfileConfig(
            id=GENERIC_FRONT_102_8X14_PROFILE_ID,
            label="Generic Front 102",
            eyebrow="Generic 102-bay shelf",
            summary="Front of the shelf, 102 bays in 8 rows with a gap in the middle.",
            panel_title="Front 102 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="top",
            bay_size="3.5",
            rows=8,
            columns=14,
            slot_layout=sparse_slot_layout(
                8,
                14,
                excluded_cells={
                    (0, 6), (0, 7),
                    (1, 6), (1, 7),
                    (2, 6), (2, 7),
                    (3, 6), (3, 7),
                    (4, 6), (4, 7),
                },
            ),
        ),
        EnclosureProfileConfig(
            id=GENERIC_FRONT_106_8X14_PROFILE_ID,
            label="Generic Front 106",
            eyebrow="Generic 106-bay shelf",
            summary="Front of the shelf, 106 bays: 96 in the main field and 10 in the side section.",
            panel_title="Front 106 Bay",
            edge_label="Front of chassis",
            face_style="front-drive",
            latch_edge="top",
            bay_size="3.5",
            rows=8,
            columns=14,
            slot_layout=merge_slot_layout_sections(
                sparse_slot_layout(
                    8,
                    2,
                    starting_slot=96,
                    excluded_cells={
                        (0, 0), (0, 1),
                        (1, 0), (1, 1),
                        (2, 0), (2, 1),
                    },
                ),
                sparse_slot_layout(8, 12),
            ),
        ),
    ]


def _profile_to_view(profile: EnclosureProfileConfig) -> EnclosureProfileView:
    slot_layout = profile.slot_layout or default_slot_layout(profile.rows, profile.columns, profile.rows * profile.columns)
    return EnclosureProfileView(
        id=profile.id,
        label=profile.label,
        eyebrow=profile.eyebrow,
        summary=profile.summary,
        panel_title=profile.panel_title or profile.label,
        edge_label=profile.edge_label,
        face_style=profile.face_style,
        latch_edge=profile.latch_edge,
        bay_size=profile.bay_size,
        rows=profile.rows,
        columns=profile.columns,
        slot_count=profile.slot_count or (profile.rows * profile.columns),
        slot_layout=slot_layout,
        row_groups=list(profile.row_groups),
        slot_hints={int(slot): list(hints) for slot, hints in (profile.slot_hints or {}).items()},
        slot_number_base=profile.slot_number_base,
        face_variant=profile.face_variant,
        manual_mapping_only=profile.manual_mapping_only,
    )


# An M.2 card or a node's rear 2-bay group sits inside a system. Step 4 adds it
# as a storage view; System Setup does not offer it as the whole system's
# Chassis layout (#952). Server-side auto-selection is unchanged.
STORAGE_VIEW_ONLY_PROFILE_IDS = frozenset({
    ESXI_AOC_SLG4_2H8M2_PROFILE_ID,
    SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID,
})
STORAGE_VIEW_ONLY_FACE_STYLES = frozenset({"nvme-carrier"})


def profile_is_system_layout(profile: EnclosureProfileConfig | EnclosureProfileView) -> bool:
    """True for a chassis or shelf face that a whole system can be drawn as."""
    return (
        profile.id not in STORAGE_VIEW_ONLY_PROFILE_IDS
        and profile.face_style not in STORAGE_VIEW_ONLY_FACE_STYLES
    )


def built_in_profile_ids() -> set[str]:
    return {profile.id for profile in _built_in_profiles()}


def _bounded_profile_reference_identifier(value: object) -> str:
    return str(value or "")[:MAX_PROFILE_REFERENCE_IDENTIFIER_LENGTH]


def build_profile_reference_warnings(settings: Settings) -> list[dict[str, str]]:
    """Describe unknown saved profile references without exposing unrelated config."""
    known_profile_ids = built_in_profile_ids() | {profile.id for profile in settings.profiles}
    warnings: list[dict[str, str]] = []

    def append_warning(
        *,
        system_id: str,
        profile_id: str,
        reference_type: str,
        enclosure_id: str | None = None,
    ) -> None:
        bounded_system_id = _bounded_profile_reference_identifier(system_id)
        bounded_profile_id = _bounded_profile_reference_identifier(profile_id)
        warning = {
            "code": "unknown_enclosure_profile",
            "system_id": bounded_system_id,
            "profile_id": bounded_profile_id,
            "reference_type": reference_type,
        }
        if enclosure_id is not None:
            bounded_enclosure_id = _bounded_profile_reference_identifier(enclosure_id)
            warning["enclosure_id"] = bounded_enclosure_id
            warning["message"] = (
                f"Layout '{bounded_profile_id}' for enclosure {bounded_enclosure_id} on system "
                f"{bounded_system_id} was not found; using fallback bay geometry."
            )
        else:
            warning["message"] = (
                f"Default layout '{bounded_profile_id}' for system {bounded_system_id} was not found; "
                "using fallback bay geometry."
            )
        warnings.append(warning)

    for system in settings.systems:
        default_profile_id = (system.default_profile_id or "").strip()
        if default_profile_id and default_profile_id not in known_profile_ids:
            append_warning(
                system_id=system.id,
                profile_id=default_profile_id,
                reference_type="default_profile_id",
            )
            if len(warnings) >= MAX_PROFILE_REFERENCE_WARNINGS:
                return warnings
        for enclosure_id, profile_id in (system.enclosure_profiles or {}).items():
            normalized_profile_id = (profile_id or "").strip()
            if normalized_profile_id and normalized_profile_id not in known_profile_ids:
                append_warning(
                    system_id=system.id,
                    profile_id=normalized_profile_id,
                    reference_type="enclosure_profiles",
                    enclosure_id=str(enclosure_id),
                )
                if len(warnings) >= MAX_PROFILE_REFERENCE_WARNINGS:
                    return warnings
    return warnings


class ProfileRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._profiles: dict[str, EnclosureProfileConfig] = {}
        for profile in [*_built_in_profiles(), *settings.profiles]:
            self._profiles[profile.id] = profile

    def list_profiles(self) -> list[EnclosureProfileView]:
        return [_profile_to_view(profile) for profile in self._profiles.values()]

    def get(self, profile_id: str | None) -> EnclosureProfileView | None:
        if not profile_id:
            return None
        profile = self._profiles.get(profile_id)
        return _profile_to_view(profile) if profile else None

    def select_profile_id(
        self,
        system: SystemConfig,
        enclosure: EnclosureOption | None = None,
    ) -> str | None:
        return self._select_profile_id(
            system,
            enclosure,
            slot_count=enclosure.slot_count if enclosure and enclosure.slot_count else None,
        )

    def resolve_for_enclosure(
        self,
        system: SystemConfig,
        enclosure: EnclosureOption | None,
        *,
        fallback_label: str | None = None,
        fallback_rows: int | None = None,
        fallback_columns: int | None = None,
        fallback_slot_count: int | None = None,
        fallback_slot_layout: list[list[int | None]] | None = None,
    ) -> EnclosureProfileView | None:
        slot_count = fallback_slot_count or (enclosure.slot_count if enclosure else None)
        profile_id = self._select_profile_id(system, enclosure, slot_count=slot_count)
        resolved = self.get(profile_id)
        if resolved is not None:
            return resolved

        rows = fallback_rows or (enclosure.rows if enclosure else None)
        columns = fallback_columns or (enclosure.columns if enclosure else None)
        slot_layout = fallback_slot_layout or (enclosure.slot_layout if enclosure else None)
        label = fallback_label or (enclosure.label if enclosure else None)
        if (
            slot_count
            and rows
            and columns
            and not slot_layout
            and (rows * columns < slot_count or columns > slot_count)
        ):
            # The fallback grid comes from the layout settings, not from this
            # enclosure; size it so every reported bay gets a cell.
            columns = min(columns, slot_count)
            rows = -(-slot_count // columns)
        if rows and columns:
            runtime_id = f"runtime-{(enclosure.id if enclosure else 'enclosure')}"
            return EnclosureProfileView(
                id=runtime_id,
                label=label or "Runtime Enclosure",
                eyebrow=system.label,
                summary="Rendered with a runtime enclosure profile inferred from the current geometry.",
                panel_title=label or "Enclosure",
                edge_label="System front",
                face_style="generic",
                latch_edge="bottom",
                bay_size=None,
                rows=rows,
                columns=columns,
                slot_count=slot_count or (rows * columns),
                slot_layout=slot_layout or default_slot_layout(rows, columns, slot_count or rows * columns),
                row_groups=[],
            )
        return None

    def _select_profile_id(
        self,
        system: SystemConfig,
        enclosure: EnclosureOption | None,
        *,
        slot_count: int | None = None,
    ) -> str | None:
        if enclosure:
            enclosure_override = (system.enclosure_profiles or {}).get(enclosure.id)
            if enclosure_override:
                return enclosure_override
            if enclosure.profile_id:
                return enclosure.profile_id

        if system.default_profile_id:
            return system.default_profile_id

        if system.truenas.platform == "core":
            # The CSE-946 stays the CORE default only while the enclosure
            # reports its 60 bays; any other bay count is drawn from the
            # reported geometry instead of being cut to or padded out to 60.
            if slot_count is None or slot_count == CORE_CSE_946_SLOT_COUNT:
                return CORE_CSE_946_PROFILE_ID
            return None
        if system.truenas.platform == "linux":
            return LINUX_GPU_SERVER_NVME_PROFILE_ID
        if system.truenas.platform == "quantastor":
            return QUANTASTOR_SSG_SHARED_24_PROFILE_ID
        if system.truenas.platform == "esxi":
            return ESXI_AOC_SLG4_2H8M2_PROFILE_ID
        if system.truenas.platform == "ipmi":
            return None

        return None
