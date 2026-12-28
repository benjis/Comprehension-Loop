from __future__ import annotations

import re
from dataclasses import dataclass

UNKNOWN_BOUNDARY_MARKER = "<unknown>"
STATE_JSON_PATH = ".cw/state.json"
CW_SLICES_PREFIX = ".cw/slices/"

BLAST_RADIUS_HEADING_PATTERN = re.compile(r"^###\s+(?:Blast Radius|影响范围)\s*$", re.IGNORECASE)
SECTION_BOUNDARY_PATTERN = re.compile(r"^#{2,3}\s+")
DETAILS_TAG_PATTERN = re.compile(r"^<details\b", re.IGNORECASE)
DESCRIPTION_SEPARATOR_PATTERN = re.compile(r"\s+—\s+|—|\s+-\s+")
BACKTICK_TOKEN_PATTERN = re.compile(r"`([^`]+)`")
LIST_ITEM_PREFIX_PATTERN = re.compile(r"^\s*[-*]\s+(.*)$")
GROUP_HEADER_PATTERN = re.compile(r"^(?:🟢|🟡|🔴|\*\*)")
EMPTY_DECLARATION_PATTERN = re.compile(r"^(?:none|无)\s*(?:—|-)", re.IGNORECASE)
PATH_EXTENSION_PATTERN = re.compile(r"\.[A-Za-z0-9]+$")


@dataclass(frozen=True)
class BlastRadiusConflict:
    first_slice_id: str
    second_slice_id: str
    overlapping_paths: tuple[str, ...]


@dataclass(frozen=True)
class BuildSchedule:
    waves: tuple[tuple[str, ...], ...]
    conflicts: tuple[BlastRadiusConflict, ...]


def parse_blast_radius(design_markdown: str, slice_id: str | None = None) -> frozenset[str] | None:
    section_lines = extract_blast_radius_section_lines(design_markdown)
    if section_lines is None:
        return None

    extracted_paths: set[str] = set()
    for raw_line in section_lines:
        stripped_line = raw_line.strip()
        if stripped_line == "":
            continue
        if EMPTY_DECLARATION_PATTERN.match(stripped_line) is not None:
            continue

        item_match = LIST_ITEM_PREFIX_PATTERN.match(raw_line)
        if item_match is None:
            continue

        item_body = item_match.group(1).strip()
        if item_body == "" or GROUP_HEADER_PATTERN.match(item_body) is not None:
            continue

        prefix_segment = DESCRIPTION_SEPARATOR_PATTERN.split(item_body, maxsplit=1)[0].strip()
        if prefix_segment == "":
            continue

        candidate_tokens = extract_candidate_path_tokens(prefix_segment)
        for token in candidate_tokens:
            normalized = normalize_blast_radius_path(token)
            if is_valid_tracked_path(normalized, slice_id):
                extracted_paths.add(normalized)

    if len(extracted_paths) == 0:
        return None
    return frozenset(extracted_paths)


def partition_build_waves(
    ordered_slice_ids: tuple[str, ...],
    blast_radius_by_slice: dict[str, frozenset[str] | None],
) -> BuildSchedule:
    wave_members: list[list[str]] = []
    conflicts: list[BlastRadiusConflict] = []
    recorded_pairs: set[tuple[str, str]] = set()

    for candidate_id in ordered_slice_ids:
        candidate_paths = blast_radius_by_slice.get(candidate_id)
        placed_wave_index: int | None = None

        for wave_index, existing_wave in enumerate(wave_members):
            has_wave_conflict = False
            for existing_id in existing_wave:
                existing_paths = blast_radius_by_slice.get(existing_id)
                overlapping = find_overlapping_paths(existing_paths, candidate_paths)
                if len(overlapping) > 0:
                    has_wave_conflict = True
                    pair_key = (existing_id, candidate_id)
                    if pair_key not in recorded_pairs:
                        recorded_pairs.add(pair_key)
                        conflicts.append(
                            BlastRadiusConflict(
                                first_slice_id=existing_id,
                                second_slice_id=candidate_id,
                                overlapping_paths=overlapping,
                            )
                        )
            if not has_wave_conflict and placed_wave_index is None:
                placed_wave_index = wave_index

        if placed_wave_index is None:
            wave_members.append([candidate_id])
        else:
            wave_members[placed_wave_index].append(candidate_id)

    final_waves = tuple(tuple(member_list) for member_list in wave_members)
    return BuildSchedule(waves=final_waves, conflicts=tuple(conflicts))


def extract_blast_radius_section_lines(design_markdown: str) -> list[str] | None:
    lines = design_markdown.splitlines()
    start_index: int | None = None
    for index, line in enumerate(lines):
        if BLAST_RADIUS_HEADING_PATTERN.match(line.strip()) is not None:
            start_index = index + 1
            break

    if start_index is None:
        return None

    collected: list[str] = []
    for line in lines[start_index:]:
        stripped = line.strip()
        if SECTION_BOUNDARY_PATTERN.match(stripped) is not None:
            break
        if DETAILS_TAG_PATTERN.match(stripped) is not None:
            break
        collected.append(line)
    return collected


def extract_candidate_path_tokens(prefix_segment: str) -> list[str]:
    backtick_matches = BACKTICK_TOKEN_PATTERN.findall(prefix_segment)
    if len(backtick_matches) > 0:
        return [token.strip() for token in backtick_matches if token.strip() != ""]

    first_token = prefix_segment.split()[0].strip(",;:()[]")
    if first_token == "":
        return []
    has_slash = "/" in first_token or "\\" in first_token
    has_extension = PATH_EXTENSION_PATTERN.search(first_token) is not None
    if has_slash or has_extension:
        return [first_token]
    return []


def normalize_blast_radius_path(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    return cleaned


def is_valid_tracked_path(normalized_path: str, slice_id: str | None) -> bool:
    if normalized_path == "":
        return False
    if normalized_path == STATE_JSON_PATH:
        return False
    if slice_id is not None:
        own_slice_prefix = f"{CW_SLICES_PREFIX}{slice_id}/"
        if normalized_path.startswith(own_slice_prefix) or normalized_path == own_slice_prefix.rstrip("/"):
            return False
    else:
        if normalized_path.startswith(CW_SLICES_PREFIX) or normalized_path == CW_SLICES_PREFIX.rstrip("/"):
            return False
    return True


def find_overlapping_paths(
    first_paths: frozenset[str] | None,
    second_paths: frozenset[str] | None,
) -> tuple[str, ...]:
    if first_paths is None or second_paths is None:
        return (UNKNOWN_BOUNDARY_MARKER,)

    overlaps: set[str] = set()
    for first_path in first_paths:
        first_dir_prefix = first_path + "/"
        for second_path in second_paths:
            second_dir_prefix = second_path + "/"
            if first_path == second_path:
                overlaps.add(first_path)
            elif second_path.startswith(first_dir_prefix):
                overlaps.add(first_path)
            elif first_path.startswith(second_dir_prefix):
                overlaps.add(second_path)

    return tuple(sorted(overlaps))
