import subprocess
from pathlib import Path

from agents.explorer_v2.ledger import MilestoneTracker, StateFingerprint, decompose_workflow_milestones
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files


def test_zero_box_checkbox_emits_get_by_text_not_get_by_label(tmp_path: Path):
    snap_before = (
        '- group "Vendors" [ref=g1]:\n'
        '  - checkbox "Apple" [ref=c1]\n'
        '  - checkbox "Apple" [ref=c2]\n'
        '- group "Sizes" [ref=g2]:\n'
        '  - checkbox "XS" [ref=c3]\n'
    )
    snap_after = (
        '- group "Vendors" [ref=g1]:\n'
        '  - checkbox "Apple" [checked] [ref=c1]\n'
        '  - checkbox "Apple" [ref=c2]\n'
        '- group "Sizes" [ref=g2]:\n'
        '  - checkbox "XS" [checked] [ref=c3]\n'
        '- status "Filtered by Apple" [ref=s1]\n'
    )
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/shop",
                "after_url": "https://example.test/shop",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {
                    "role": "checkbox",
                    "name": "Apple",
                    "container_role": "group",
                    "container_anchor_text": "Vendors",
                    "observed_count": 2,
                    "box_w": 0,
                    "box_h": 0,
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="shop",
        class_name="ShopPage",
        test_title="Filter by Apple",
        compact_trace=compact_trace,
    )
    pom_path = tmp_path / "ShopPage.ts"
    spec_path = tmp_path / "shop.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)

    pom_code = pom_path.read_text(encoding="utf-8")
    assert '.getByText("Apple", { exact: true })' in pom_code
    assert ".getByLabel(" not in pom_code

    ast_script = Path(__file__).resolve().parents[1] / "validators" / "ast_validator.js"
    proc = subprocess.run(
        ["node", str(ast_script), str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"AST validator failed: {proc.stdout}\n{proc.stderr}"


def test_milestone_tracker_satisfies_submit_and_confirm_from_transient_toast():
    goal = (
        "Add an Espresso to the cart, open the payment details modal, "
        "fill Name and Email, submit the order, and verify the purchase confirmation message."
    )
    tracker = MilestoneTracker(decompose_workflow_milestones(goal))
    assert len(tracker.milestones) >= 4

    fp0 = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a0", control_states_hash="c0", modal_state_hash="", container_state_hash="k0", digest="d0")
    fp1 = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a1", control_states_hash="c1", modal_state_hash="", container_state_hash="k1", digest="d1")
    fp2 = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a2", control_states_hash="c2", modal_state_hash="m1", container_state_hash="k1", digest="d2")
    fp3 = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a3", control_states_hash="c3", modal_state_hash="m1", container_state_hash="k1", digest="d3")
    fp4 = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a4", control_states_hash="c4", modal_state_hash="", container_state_hash="k2", digest="d4")

    # 1. Add Espresso
    tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Espresso"},
        before_url="https://coffee-cart.app/",
        after_url="https://coffee-cart.app/",
        before_snapshot='- button "Espresso"',
        after_snapshot='- button "Espresso"\n- link "cart (1)"',
        before_controls=[],
        after_controls=[],
        before_fp=fp0,
        after_fp=fp1,
    )
    # 2. Open payment modal
    tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Total: $10.00", "container_anchor_text": "Payment details"},
        before_url="https://coffee-cart.app/",
        after_url="https://coffee-cart.app/",
        before_snapshot='- button "Total: $10.00"',
        after_snapshot='- dialog "Payment details"\n- textbox "Name"\n- textbox "Email"',
        before_controls=[],
        after_controls=[],
        before_fp=fp1,
        after_fp=fp2,
    )
    # 3. Fill Name and Email
    tracker.evaluate_post_action(
        action="type",
        target={"role": "textbox", "name": "Name"},
        before_url="https://coffee-cart.app/",
        after_url="https://coffee-cart.app/",
        before_snapshot='- textbox "Name"\n- textbox "Email"',
        after_snapshot='- textbox "Name": "Alex"\n- textbox "Email": "alex@example.test"',
        before_controls=[],
        after_controls=[],
        before_fp=fp2,
        after_fp=fp3,
        input_text="Alex",
        before_input_values={"Name": "", "Email": ""},
        after_input_values={"Name": "Alex", "Email": "alex@example.test"},
    )
    # 4. Submit order -> modal closes, transient toast fires
    tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Submit"},
        before_url="https://coffee-cart.app/",
        after_url="https://coffee-cart.app/",
        before_snapshot='- dialog "Payment details"\n- textbox "Name"\n- button "Submit"',
        after_snapshot='- button "Espresso"\n- link "cart (0)"',
        before_controls=[],
        after_controls=[],
        before_fp=fp3,
        after_fp=fp4,
        transient_events=[{"role": "status", "text": "Thanks for your purchase. Please check your email for payment."}],
    )

    assert tracker.pending_milestones() == []


def test_unique_zero_box_checkbox_emits_get_by_text_and_passes_ast(tmp_path: Path):
    snap_before = (
        '- checkbox "XS" [ref=c1]\n'
        '- checkbox "Apple" [ref=c2]\n'
    )
    snap_after = (
        '- checkbox "XS" [checked] [ref=c1]\n'
        '- checkbox "Apple" [ref=c2]\n'
        '- status "1 product(s) found" [ref=s1]\n'
    )
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/shop",
                "after_url": "https://example.test/shop",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {
                    "role": "checkbox",
                    "name": "XS",
                    "observed_count": 1,
                    "box_w": 0,
                    "box_h": 0,
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="shop_unique",
        class_name="ShopUniquePage",
        test_title="Filter by XS",
        compact_trace=compact_trace,
    )
    pom_path = tmp_path / "ShopUniquePage.ts"
    spec_path = tmp_path / "shop_unique.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)

    pom_code = pom_path.read_text(encoding="utf-8")
    assert '.getByText("XS", { exact: true })' in pom_code
    assert ".getByLabel(" not in pom_code

    ast_script = Path(__file__).resolve().parents[1] / "validators" / "ast_validator.js"
    proc = subprocess.run(
        ["node", str(ast_script), str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"AST validator failed: {proc.stdout}\n{proc.stderr}"


def test_milestone_tracker_satisfies_submit_on_modal_close_and_values_cleared():
    tracker = MilestoneTracker(decompose_workflow_milestones("Fill Name and Email, then submit the order."))
    fp_open = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a1", control_states_hash="c1", modal_state_hash="m1", container_state_hash="k1", digest="d1")
    fp_closed = StateFingerprint(url="https://coffee-cart.app/", ax_structure_hash="a2", control_states_hash="c2", modal_state_hash="", container_state_hash="k2", digest="d2")

    tracker.evaluate_post_action(
        action="type",
        target={"role": "textbox", "name": "Name"},
        before_url="https://coffee-cart.app/",
        after_url="https://coffee-cart.app/",
        before_snapshot='- textbox "Name"',
        after_snapshot='- textbox "Name"',
        before_controls=[],
        after_controls=[],
        before_fp=fp_open,
        after_fp=fp_open,
        input_text="Alex",
        before_input_values={"Name": "", "Email": ""},
        after_input_values={"Name": "Alex", "Email": "alex@example.test"},
    )
    tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Submit"},
        before_url="https://coffee-cart.app/",
        after_url="https://coffee-cart.app/",
        before_snapshot='- dialog "Payment details"\n- button "Submit"',
        after_snapshot='- button "Espresso"',
        before_controls=[],
        after_controls=[],
        before_fp=fp_open,
        after_fp=fp_closed,
        before_input_values={"Name": "Alex", "Email": "alex@example.test"},
        after_input_values={"Name": "", "Email": ""},
        transient_events=[],
    )
    assert tracker.pending_milestones() == []


def test_clipped_wrapper_checkbox_bypasses_get_by_label_fast_path(tmp_path: Path):
    snap_before = '- generic [ref=e26]:\n  - checkbox "XS" [ref=c1]\n'
    snap_after = '- generic [ref=e26]:\n  - checkbox "XS" [checked] [ref=c1]\n- status "1 product(s) found" [ref=s1]\n'
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/shop",
                "after_url": "https://example.test/shop",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {
                    "role": "checkbox",
                    "name": "XS",
                    "click_wrapper_ref": "e26",
                    "click_wrapper_role": "generic",
                    "click_wrapper_name": "XS",
                    "captured_locator": 'getByLabel("XS", { exact: true })',
                    "captured_locator_verified": True,
                    "captured_locator_count": 1,
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="shop_wrapper",
        class_name="ShopWrapperPage",
        test_title="Filter by XS wrapper",
        compact_trace=compact_trace,
    )
    pom_path = tmp_path / "ShopWrapperPage.ts"
    spec_path = tmp_path / "shop_wrapper.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)

    pom_code = pom_path.read_text(encoding="utf-8")
    assert '.getByText("XS", { exact: true })' in pom_code
    assert ".getByLabel(" not in pom_code

    ast_script = Path(__file__).resolve().parents[1] / "validators" / "ast_validator.js"
    proc = subprocess.run(
        ["node", str(ast_script), str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"AST validator failed: {proc.stdout}\n{proc.stderr}"


def test_landmark_scoped_clipped_checkbox_emits_get_by_text(tmp_path: Path):
    snap_before = '- main:\n  - generic [ref=e26]:\n    - checkbox "XS" [ref=c1]\n'
    snap_after = '- main:\n  - generic [ref=e26]:\n    - checkbox "XS" [checked] [ref=c1]\n  - status "1 product(s) found" [ref=s1]\n'
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/shop",
                "after_url": "https://example.test/shop",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {
                    "role": "checkbox",
                    "name": "XS",
                    "landmark": {"role": "main"},
                    "click_wrapper_ref": "e26",
                    "click_wrapper_role": "generic",
                    "click_wrapper_name": "XS",
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="shop_landmark",
        class_name="ShopLandmarkPage",
        test_title="Filter by XS in main",
        compact_trace=compact_trace,
    )
    pom_path = tmp_path / "ShopLandmarkPage.ts"
    spec_path = tmp_path / "shop_landmark.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)

    pom_code = pom_path.read_text(encoding="utf-8")
    assert 'this.root.getByRole("main").getByText("XS", { exact: true })' in pom_code

    ast_script = Path(__file__).resolve().parents[1] / "validators" / "ast_validator.js"
    proc = subprocess.run(
        ["node", str(ast_script), str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"AST validator failed: {proc.stdout}\n{proc.stderr}"


def test_compact_delta_summary_surfaces_transient_toast():
    from agents.explorer_v2.perception import compact_delta_summary

    summary = compact_delta_summary(
        "https://coffee-cart.app/",
        "https://coffee-cart.app/",
        '- button "Espresso"',
        '- button "Espresso"',
        transient_events=[
            {"role": "status", "text": "Thanks for your purchase. Please check your email for payment."}
        ],
    )
    assert "Thanks for your purchase" in summary


def test_clipped_checkbox_compilation_passes_pydantic_and_ast(tmp_path: Path):
    snap_before = '- main:\n  - generic [ref=e26]:\n    - checkbox "XS" [ref=c1]\n'
    snap_after = '- main:\n  - generic [ref=e26]:\n    - checkbox "XS" [checked] [ref=c1]\n  - status "1 product(s) found" [ref=s1]\n'
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/shop",
                "after_url": "https://example.test/shop",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {
                    "role": "checkbox",
                    "name": "XS",
                    "landmark": {"role": "main"},
                    "click_wrapper_ref": "e26",
                    "click_wrapper_role": "generic",
                    "click_wrapper_name": "XS",
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="shop_pydantic",
        class_name="ShopPydanticPage",
        test_title="Filter by XS Pydantic check",
        compact_trace=compact_trace,
    )
    pom_path = tmp_path / "ShopPydanticPage.ts"
    spec_path = tmp_path / "shop_pydantic.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)

    pom_code = pom_path.read_text(encoding="utf-8")
    assert 'this.root.getByRole("main").getByText("XS", { exact: true })' in pom_code

    ast_script = Path(__file__).resolve().parents[1] / "validators" / "ast_validator.js"
    proc = subprocess.run(
        ["node", str(ast_script), str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"AST validator failed: {proc.stdout}\n{proc.stderr}"
