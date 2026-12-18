import unittest

from sonic_change.grub_boot_planner import GrubPlanError, build_one_shot_plan, parse_grub_menu, simulate_one_shot


CFG = """\
set timeout=5
if [ -s $prefix/grubenv ]; then
    load_env
fi
if [ "${saved_entry}" ]; then
    set default="${saved_entry}"
fi
if [ "${next_entry}" ]; then
    set default="${next_entry}"
    unset next_entry
    save_env next_entry
fi
menuentry 'SONiC-OS-new' {
    linux /image-new/boot/vmlinuz
}
menuentry 'SONiC-OS-old' {
    linux /image-old/boot/vmlinuz
}
menuentry ONIE {
    chainloader /EFI/onie/grubx64.efi
}
"""

ENV = "saved_entry=0\n"


class GrubBootPlannerTests(unittest.TestCase):
    def test_menu_parser_matches_sonic_installer_image_order(self):
        menu = parse_grub_menu(CFG)
        self.assertEqual(menu["installed_images"], ["SONiC-OS-new", "SONiC-OS-old"])
        self.assertEqual(menu["image_indices"]["SONiC-OS-old"], 1)
        self.assertTrue(menu["numeric_index_mapping_safe"])

    def test_builds_old_default_and_new_one_shot_plan(self):
        plan = build_one_shot_plan(CFG, ENV, "SONiC-OS-old", "SONiC-OS-new")
        self.assertEqual(plan["persistent_fallback_index"], 1)
        self.assertEqual(plan["one_shot_candidate_index"], 0)
        self.assertEqual(plan["actions"][1]["command"], "sonic-installer set-default SONiC-OS-old")
        self.assertEqual(plan["actions"][2]["command"], "sonic-installer set-next-boot SONiC-OS-new")
        self.assertFalse(plan["ready_for_reboot_review"])

    def test_next_entry_must_be_absent_before_planning(self):
        with self.assertRaises(GrubPlanError):
            build_one_shot_plan(CFG, "saved_entry=0\nnext_entry=1\n", "SONiC-OS-old", "SONiC-OS-new")

    def test_missing_saved_entry_is_rejected(self):
        with self.assertRaises(GrubPlanError):
            build_one_shot_plan(CFG, "", "SONiC-OS-old", "SONiC-OS-new")

    def test_interleaved_menu_entries_fail_closed(self):
        cfg = CFG.replace(
            "menuentry 'SONiC-OS-old'",
            "menuentry ONIE {\n chainloader /onie\n}\nmenuentry 'SONiC-OS-old'",
        )
        with self.assertRaises(GrubPlanError):
            parse_grub_menu(cfg)

    def test_submenus_fail_closed(self):
        cfg = CFG.replace(
            "menuentry 'SONiC-OS-new'",
            "submenu 'Advanced options' {\\n menuentry 'SONiC-OS-new'",
        )
        with self.assertRaises(GrubPlanError):
            parse_grub_menu(cfg)

    def test_indented_menu_entries_fail_closed(self):
        cfg = CFG.replace("menuentry 'SONiC-OS-new'", "  menuentry 'SONiC-OS-new'")
        with self.assertRaises(GrubPlanError):
            parse_grub_menu(cfg)

    def test_missing_one_shot_semantics_fail_closed(self):
        cfg = CFG.replace('    unset next_entry\n    save_env next_entry\n', '')
        with self.assertRaises(GrubPlanError):
            build_one_shot_plan(cfg, ENV, "SONiC-OS-old", "SONiC-OS-new")

    def test_boot_failure_falls_back_to_old_saved_entry(self):
        plan = build_one_shot_plan(CFG, ENV, "SONiC-OS-old", "SONiC-OS-new")
        result = simulate_one_shot(plan, boot_succeeds=False, health_passes=False)
        self.assertEqual(result["first_boot_entry"], "0")
        self.assertEqual(result["second_boot_entry"], "1")
        self.assertEqual(result["final_persistent_default"], "1")
        self.assertEqual(result["result"], "FALLBACK_TO_PREVIOUS_IMAGE")

    def test_health_failure_falls_back_to_old_saved_entry(self):
        plan = build_one_shot_plan(CFG, ENV, "SONiC-OS-old", "SONiC-OS-new")
        result = simulate_one_shot(plan, boot_succeeds=True, health_passes=False)
        self.assertEqual(result["second_boot_entry"], "1")
        self.assertFalse(result["candidate_committed"])

    def test_success_commits_candidate_only_after_health(self):
        plan = build_one_shot_plan(CFG, ENV, "SONiC-OS-old", "SONiC-OS-new")
        result = simulate_one_shot(plan, boot_succeeds=True, health_passes=True)
        self.assertTrue(result["candidate_committed"])
        self.assertEqual(result["final_persistent_default"], "0")

    def test_image_specific_config_layer_is_an_explicit_gate(self):
        plan = build_one_shot_plan(
            CFG, ENV, "SONiC-OS-old", "SONiC-OS-new", etc_sonic_image_specific=True
        )
        gate = next(g for g in plan["gates"] if g["gate"] == "per_image_config_or_external_restore_verified")
        self.assertTrue(gate["passed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
