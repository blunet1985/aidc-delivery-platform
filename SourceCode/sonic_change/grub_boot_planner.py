#!/usr/bin/env python3
"""Offline GRUB one-shot boot planning for SONiC image upgrades.

This module never invokes grub-set-default, grub-reboot, reboot, SSH or Ansible.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


class GrubPlanError(ValueError):
    pass


def parse_grub_menu(grub_cfg: str, image_prefix: str = "SONiC-OS") -> dict[str, Any]:
    entries: list[str] = []
    for line in grub_cfg.splitlines():
        if re.match(r"^\s*submenu\s+", line):
            raise GrubPlanError("GRUB submenus are not supported by this sonic-installer index mapper")
        if line.lstrip().startswith("menuentry ") and not line.startswith("menuentry "):
            raise GrubPlanError("indented/nested menuentry is not safely mappable by this sonic-installer backend")
    pattern = re.compile(
        r"""^\s*menuentry\s+(?:'([^']+)'|"([^"]+)"|([^\s{]+))""",
        re.MULTILINE,
    )
    for match in pattern.finditer(grub_cfg):
        title = next(group for group in match.groups() if group is not None)
        entries.append(title)

    image_entries = [title for title in entries if image_prefix in title]
    if not image_entries:
        raise GrubPlanError(f"no menu entries contain image prefix {image_prefix!r}")

    first_non_image = next(
        (index for index, title in enumerate(entries) if image_prefix not in title),
        len(entries),
    )
    if any(image_prefix in title for title in entries[first_non_image:]):
        raise GrubPlanError(
            "SONiC image menu entries are interleaved with non-image entries; "
            "sonic-installer's filtered index may not match GRUB's real menu index"
        )

    return {
        "all_menu_entries": entries,
        "installed_images": image_entries,
        "image_indices": {title: index for index, title in enumerate(image_entries)},
        "non_image_entries": [title for title in entries if image_prefix not in title],
        "numeric_index_mapping_safe": True,
    }


def parse_grubenv(grubenv_text: str) -> dict[str, str | None]:
    values: dict[str, str | None] = {"saved_entry": None, "next_entry": None}
    for line in grubenv_text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in values:
            values[key] = value.strip() or None
    return values


def verify_grub_cfg_semantics(grub_cfg: str) -> dict[str, bool]:
    return {
        "uses_saved_entry": bool(re.search(r"""set\s+default=["']?\$\{saved_entry\}""", grub_cfg)),
        "next_entry_overrides_default": bool(re.search(r"""set\s+default=["']?\$\{next_entry\}""", grub_cfg)),
        "clears_next_entry": bool(re.search(r"""unset\s+next_entry""", grub_cfg)),
        "persists_next_entry_clear": bool(re.search(r"""save_env\s+next_entry""", grub_cfg)),
    }


def _index(value: str | None, name: str, image_count: int) -> int:
    if value is None:
        raise GrubPlanError(f"grubenv {name} is missing")
    if not value.isdigit():
        raise GrubPlanError(f"grubenv {name} must be a numeric index in this SONiC GRUB backend")
    number = int(value)
    if number < 0 or number >= image_count:
        raise GrubPlanError(f"grubenv {name}={number} is outside the SONiC image list")
    return number


def build_one_shot_plan(
    grub_cfg: str,
    grubenv_text: str,
    current_image: str,
    candidate_image: str,
    *,
    etc_sonic_image_specific: bool = False,
) -> dict[str, Any]:
    menu = parse_grub_menu(grub_cfg)
    semantics = verify_grub_cfg_semantics(grub_cfg)
    missing_semantics = [key for key, passed in semantics.items() if not passed]
    if missing_semantics:
        raise GrubPlanError("target grub.cfg lacks required saved/one-shot semantics: " + ", ".join(missing_semantics))

    images = menu["installed_images"]
    if current_image not in images:
        raise GrubPlanError(f"current image {current_image!r} is not in the installed SONiC image list")
    if candidate_image not in images:
        raise GrubPlanError(f"candidate image {candidate_image!r} is not in the installed SONiC image list")
    if current_image == candidate_image:
        raise GrubPlanError("candidate image must differ from current image")

    env = parse_grubenv(grubenv_text)
    if env["next_entry"] is not None:
        raise GrubPlanError("a pending next_entry already exists; resolve it before preparing another one-shot boot")
    initial_saved_index = _index(env["saved_entry"], "saved_entry", len(images))
    fallback_index = menu["image_indices"][current_image]
    candidate_index = menu["image_indices"][candidate_image]

    actions = [
        {
            "step": 1,
            "action": "CAPTURE_BOOT_BASELINE",
            "purpose": "Archive current image, ordered menu entries, grubenv and grub.cfg hashes before any write.",
            "command": "READ_ONLY_ONLY",
        },
        {
            "step": 2,
            "action": "SET_PERSISTENT_FALLBACK",
            "purpose": "Keep the currently running image as the persistent default before arming a one-shot candidate boot.",
            "command": f"sonic-installer set-default {current_image}",
            "expected_grubenv": {"saved_entry": str(fallback_index)},
        },
        {
            "step": 3,
            "action": "ARM_ONE_SHOT_CANDIDATE",
            "purpose": "Select the candidate for exactly one reboot while preserving the old image as saved_entry.",
            "command": f"sonic-installer set-next-boot {candidate_image}",
            "expected_grubenv": {"saved_entry": str(fallback_index), "next_entry": str(candidate_index)},
        },
        {
            "step": 4,
            "action": "VERIFY_BOOT_ENVIRONMENT",
            "purpose": "Read back grubenv and verify the saved fallback and one-shot candidate indices before reboot.",
            "command": "grub-editenv /host/grub/grubenv list",
        },
        {
            "step": 5,
            "action": "VERIFY_CANDIDATE_IMAGE_PATH",
            "purpose": "Check image directory exists; this is not proof that kernel/initrd/services/dataplane can boot.",
            "command": "sonic-installer verify-next-image",
        },
        {
            "step": 6,
            "action": "AUTHORIZE_SINGLE_REBOOT",
            "purpose": "Requires all independent backup, compatibility, OOB and maintenance-window gates to pass.",
            "command": "MANUAL_APPROVAL_REQUIRED",
        },
        {
            "step": 7,
            "action": "VERIFY_ONE_SHOT_CONSUMED",
            "purpose": "After candidate boot, verify Current=candidate, saved_entry=fallback and next_entry is absent.",
            "command": "READ_ONLY_ONLY",
        },
        {
            "step": 8,
            "action": "COMMIT_CANDIDATE_AFTER_HEALTH_CHECKS",
            "purpose": "Only after all post-boot health and traffic checks pass, make candidate the persistent default.",
            "command": f"sonic-installer set-default {candidate_image}",
            "expected_grubenv": {"saved_entry": str(candidate_index), "next_entry": None},
        },
    ]

    gates = [
        {"gate": "grubenv_write_readback", "passed": False,
         "description": "A dedicated lab test has proved grub-reboot writes next_entry and GRUB consumes it."},
        {"gate": "previous_image_boot_tested", "passed": False,
         "description": "The previous image has been boot-tested on the same platform and is known-good."},
        {"gate": "per_image_config_or_external_restore_verified", "passed": etc_sonic_image_specific,
         "description": "The old image's /etc/sonic layer is isolated, or an external restore procedure is proven."},
        {"gate": "config_migration_rollback_tested", "passed": False,
         "description": "A-to-B-to-A has proved that the previous image boots with its correct pre-upgrade configuration."},
        {"gate": "oob_recovery_verified", "passed": False,
         "description": "Serial console/BMC/OOB recovery is available and tested."},
        {"gate": "candidate_health_checks_defined", "passed": False,
         "description": "Version, config-setup, Redis, critical containers, ASIC, ports, BGP and traffic checks are defined."},
    ]

    return {
        "mode": "PLAN_ONLY",
        "execution_implemented": False,
        "current_image": current_image,
        "candidate_image": candidate_image,
        "menu": menu,
        "grub_cfg_semantics": semantics,
        "grubenv_before": env,
        "initial_saved_image": images[initial_saved_index],
        "persistent_fallback_image": current_image,
        "persistent_fallback_index": fallback_index,
        "one_shot_candidate_index": candidate_index,
        "actions": actions,
        "gates": gates,
        "blocking_gates": [gate for gate in gates if not gate["passed"]],
        "ready_for_reboot_review": all(gate["passed"] for gate in gates),
        "critical_notes": [
            "The standard sonic-installer GRUB path runs the image installer and then grub-set-default 0 before config-setup backup.",
            "The SONiC Huawei RPM Package branch executes the image file directly and returns early; do not assume standard migration behavior.",
            "sonic-installer verify-next-image in this target implementation only checks that the selected image directory exists.",
            "The target grub.cfg consumes next_entry, clears it and saves the cleared value before booting the selected entry.",
            "The candidate must not become saved_entry until all post-boot and traffic health checks pass.",
        ],
        "notice": "This tool only parses text and generates a plan. It never runs grub-set-default, grub-reboot, installer, reboot or switch commands.",
    }


def simulate_one_shot(plan: dict[str, Any], boot_succeeds: bool, health_passes: bool) -> dict[str, Any]:
    saved = str(plan["persistent_fallback_index"])
    next_entry: str | None = str(plan["one_shot_candidate_index"])
    first_boot_entry = next_entry
    next_entry = None

    if not boot_succeeds:
        return {
            "simulation_only": True, "first_boot_entry": first_boot_entry,
            "first_boot_reached_userspace": False, "next_entry_after_first_grub_selection": next_entry,
            "saved_entry_after_first_grub_selection": saved, "second_boot_entry": saved,
            "final_persistent_default": saved, "candidate_committed": False,
            "result": "FALLBACK_TO_PREVIOUS_IMAGE",
        }
    if not health_passes:
        return {
            "simulation_only": True, "first_boot_entry": first_boot_entry,
            "first_boot_reached_userspace": True, "next_entry_after_first_grub_selection": next_entry,
            "saved_entry_after_first_grub_selection": saved, "second_boot_entry": saved,
            "final_persistent_default": saved, "candidate_committed": False,
            "result": "POSTCHECK_FAILED_FALLBACK_TO_PREVIOUS_IMAGE",
        }
    committed = str(plan["one_shot_candidate_index"])
    return {
        "simulation_only": True, "first_boot_entry": first_boot_entry,
        "first_boot_reached_userspace": True, "next_entry_after_first_grub_selection": next_entry,
        "saved_entry_after_first_grub_selection": saved, "second_boot_entry": None,
        "final_persistent_default": committed, "candidate_committed": True,
        "result": "HEALTHY_CANDIDATE_COMMITTED",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline SONiC GRUB one-shot boot planner")
    parser.add_argument("--grub-cfg", required=True)
    parser.add_argument("--grubenv", required=True)
    parser.add_argument("--current-image", required=True)
    parser.add_argument("--candidate-image", required=True)
    parser.add_argument("--etc-sonic-image-specific", action="store_true")
    parser.add_argument("--simulate", choices=["boot-fail", "health-fail", "success"])
    args = parser.parse_args()
    try:
        result = build_one_shot_plan(
            Path(args.grub_cfg).read_text(encoding="utf-8"),
            Path(args.grubenv).read_text(encoding="utf-8"),
            args.current_image, args.candidate_image,
            etc_sonic_image_specific=args.etc_sonic_image_specific,
        )
        if args.simulate:
            result["simulation"] = simulate_one_shot(
                result, boot_succeeds=args.simulate != "boot-fail",
                health_passes=args.simulate == "success",
            )
    except (OSError, GrubPlanError, ValueError) as exc:
        print(f"GRUB PLAN ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
