"""Residual #1152 fit parity through the production probe, with a fake Orca."""
import json
from types import SimpleNamespace
import zipfile

import pytest

from print_handy.core import color_geometry, orca_adapter as oa
from tests.bound_names import setattr_bound
from print_handy.jobs import slice as jobs_slice


@pytest.fixture
def probe(tmp_path, monkeypatch):
    templates = tmp_path / 'templates'
    templates.mkdir()
    for name in ('machine', 'process', 'filament'):
        (templates / f'{name}.json').write_text('{}')
    monkeypatch.setattr(oa, 'TEMPLATES', templates)
    monkeypatch.setattr(oa, '_fit_exclusion_polygon', lambda state=None: ())
    monkeypatch.setattr(oa, '_footprint', lambda *a: ([(0, 0), (20, 0), (20, 20), (0, 20)], 0, 10))
    machines = []

    def spawn(cmd, timeout, cwd):
        machines.append(json.loads(open(cmd[cmd.index('--load-settings') + 1].split(';')[0]).read()))
        with zipfile.ZipFile(cwd / 'probe.3mf', 'w') as archive:
            archive.writestr('Metadata/model_settings.config',
                             '<config><plate><metadata key="plater_id" value="1"/></plate></config>')
        return SimpleNamespace(returncode=0, stderr='', stdout='')

    monkeypatch.setattr(oa, '_spawn_slicer', spawn)
    monkeypatch.setattr(oa, 'export_geometry', lambda *a: {'build_bounds_mm': [(100, 120), (100, 120), (0, 10)]})
    return tmp_path / 'part.stl', machines


@pytest.mark.parametrize('kind', ['outer_only', 'brim_ears', 'outer_and_inner', 'inner_only'])
def test_probe_machine_reserves_every_explicit_brim(probe, kind):
    source, machines = probe
    state = {'bed_mm': [220, 220], 'max_print_height_mm': 220,
             'resolved_retraction_mm': [0], 'resolved_hop_types': ['Normal Lift']}
    assert oa.orca_plate_capacity(source, state, copy_limit=1,
                                  brim_policy={'type': kind, 'width_mm': 5}) == 1
    assert machines[0]['printable_area'] == ['6.0x6.0', '214.0x6.0', '214.0x214.0', '6.0x214.0']


def test_probe_preserves_native_polygon_and_refuses_overlap(probe, monkeypatch):
    source, machines = probe
    polygon = ((0, 0), (110, 0), (110, 220), (0, 220))
    monkeypatch.setattr(oa, '_fit_exclusion_polygon', lambda state=None: polygon)
    assert oa.orca_plate_capacity(source, {'bed_mm': [220, 220]}, copy_limit=1) == 0
    assert machines[0]['bed_exclude_area'] == ['0x0', '110x0', '110x220', '0x220']


def test_probe_accepts_nonoverlapping_exclusion(probe, monkeypatch):
    source, _ = probe
    monkeypatch.setattr(oa, '_fit_exclusion_polygon', lambda state=None: ((0, 0), (18, 0), (18, 28), (0, 28)))
    assert oa.orca_plate_capacity(source, {'bed_mm': [220, 220]}, copy_limit=1) == 1


@pytest.mark.parametrize('height, expected', [(220.0, 1), (220.001, 0), (220.049, 0)])
def test_single_probe_uses_strict_slice_height(probe, monkeypatch, height, expected):
    source, machines = probe
    monkeypatch.setattr(oa, '_footprint', lambda *a: ([(0, 0), (20, 0), (20, 20), (0, 20)], 0, height))
    assert oa.orca_plate_capacity(source, {'bed_mm': [220, 220], 'max_print_height_mm': 220}, copy_limit=1) == expected
    if not expected:
        assert machines == []


@pytest.mark.parametrize('height, expected', [(220.0, 1), (220.001, 0), (220.049, 0)])
def test_multi_probe_uses_strict_slice_height(probe, monkeypatch, tmp_path, height, expected):
    source = tmp_path / 'multi.3mf'
    with zipfile.ZipFile(source, 'w'):
        pass
    setattr_bound(monkeypatch, jobs_slice, 'plate_manifest', lambda *a: {'plates': [{'object_ids': ['1']}]})
    monkeypatch.setattr(color_geometry, '_world_bounds', lambda *a: [[(0, 20), (0, 20), (0, height)]])
    assert oa._multi_plate_capacity(source, {'bed_mm': [220, 220], 'max_print_height_mm': 220}) == expected


def test_multi_probe_uses_polygon_rectangle_cover_once(probe, monkeypatch, tmp_path):
    source = tmp_path / 'multi.3mf'
    with zipfile.ZipFile(source, 'w'):
        pass
    monkeypatch.setattr(oa, '_fit_exclusion_polygon', lambda state=None: ((0, 0), (110, 0), (110, 220), (0, 220)))
    setattr_bound(monkeypatch, jobs_slice, 'plate_manifest', lambda *a: {'plates': [{'object_ids': ['1']}]})
    monkeypatch.setattr(color_geometry, '_world_bounds', lambda *a: [[(0, 150), (0, 150), (0, 10)]])
    assert oa._multi_plate_capacity(source, {'bed_mm': [220, 220]}) == 0


def test_multi_probe_reserves_feature_clearance_at_exclusions(probe, monkeypatch, tmp_path):
    source = tmp_path / 'multi.3mf'
    with zipfile.ZipFile(source, 'w'):
        pass
    monkeypatch.setattr(oa, '_fit_exclusion_polygon', lambda state=None: ((0, 0), (110, 0), (110, 220), (0, 220)))
    setattr_bound(monkeypatch, jobs_slice, 'plate_manifest', lambda *a: {'plates': [{'object_ids': ['1']}]})
    monkeypatch.setattr(color_geometry, '_world_bounds', lambda *a: [[(0, 100), (0, 100), (0, 10)]])
    # 100 mm model + 5 mm feature on both sides needs 110 mm of the
    # 110 mm remaining strip, but still owes the 1 mm bed edge margin.
    assert oa._multi_plate_capacity(source, {'bed_mm': [220, 220]}, single_margin=6) == 0


def test_active_printer_exclusion_reader_returns_points_not_rectangles(monkeypatch):
    polygon = ((0, 0), (18, 0), (18, 28), (0, 28))
    model = SimpleNamespace(adapter=SimpleNamespace(facts={'bed_exclude_area': SimpleNamespace(value=polygon)}))
    monkeypatch.setattr(oa.settings, 'current', lambda: {'printer': {'model': 'fixture'}})
    monkeypatch.setitem(oa.printers.MODELS, 'fixture', model)
    assert oa._fit_exclusion_polygon() == polygon


def test_active_printer_lookup_failure_is_unknown(monkeypatch):
    monkeypatch.setattr(oa.settings, 'current', lambda: {'printer': {'model': 'not-a-model'}})
    with pytest.raises(RuntimeError, match='cannot resolve printer bed exclusions'):
        oa._fit_exclusion_polygon()


# --- #1195: the job's printer's exclusions, never the default printer's -------

def _two_models(monkeypatch, default_polygon, other_polygon):
    def model(polygon):
        return SimpleNamespace(adapter=SimpleNamespace(
            facts={'bed_exclude_area': SimpleNamespace(value=polygon)} if polygon else {}))
    monkeypatch.setattr(oa.settings, 'current', lambda: {'printer': {'model': 'default-fixture'}})
    monkeypatch.setitem(oa.printers.MODELS, 'default-fixture', model(default_polygon))
    monkeypatch.setitem(oa.printers.MODELS, 'other-fixture', model(other_polygon))


def test_the_job_printers_exclusion_wins_over_the_default_printers(monkeypatch):
    a1_mini_like = ((0, 0), (18, 0), (18, 28), (0, 28))
    _two_models(monkeypatch, a1_mini_like, ())
    # A second printer with no exclusion gets none, though the default has one.
    assert oa._fit_exclusion_polygon({'printer_model': 'other-fixture'}) == ()
    # And the reverse: the second printer's exclusion applies to its own job.
    _two_models(monkeypatch, (), a1_mini_like)
    assert oa._fit_exclusion_polygon({'printer_model': 'other-fixture'}) == a1_mini_like
    # No model named: the default printer, as on a single-printer install.
    assert oa._fit_exclusion_polygon({}) == ()


def test_multi_plate_probe_reads_the_job_printer_from_its_state(monkeypatch, tmp_path):
    source = tmp_path / 'multi.3mf'
    with zipfile.ZipFile(source, 'w'):
        pass
    _two_models(monkeypatch, ((0, 0), (110, 0), (110, 220), (0, 220)), ())
    setattr_bound(monkeypatch, jobs_slice, 'plate_manifest', lambda *a: {'plates': [{'object_ids': ['1']}]})
    monkeypatch.setattr(color_geometry, '_world_bounds', lambda *a: [[(0, 150), (0, 150), (0, 10)]])
    # The default printer's exclusion blocks a 150 mm plate ...
    assert oa._multi_plate_capacity(source, {'bed_mm': [220, 220]}) == 0
    # ... but the job's own printer has none, so the plate fits.
    assert oa._multi_plate_capacity(source, {'bed_mm': [220, 220], 'printer_model': 'other-fixture'}) == 1


def test_intake_fit_state_names_the_job_printer_model(monkeypatch):
    from print_handy.core import prepared_intake as pi
    from print_handy.intake import fit_flow as intake_fit_flow
    roster = {'second': {'id': 'second', 'model': 'other-fixture'}}

    def by_id(printer_id, data=None):
        if printer_id not in roster:
            raise pi.settings.SettingsError(f'no printer with id {printer_id!r} is configured')
        return roster[printer_id]

    monkeypatch.setattr(pi.settings, 'by_id', by_id)
    monkeypatch.setattr(pi.settings, 'default_printer_id', lambda data=None: 'first')
    monkeypatch.setattr(pi.settings, 'view_for', lambda printer_id, data=None: {
        'printer': {'bed_mm': [270, 270], 'max_print_height_mm': 270}})
    state = {'bed_mm': [220, 220]}
    # A second printer's job is probed on that printer's own build volume,
    # never the default printer's bed (a U1 job was fit on the AD5X bed).
    assert intake_fit_flow._fit_state(state, {'printer_id': 'second'}) == {
        'bed_mm': [270.0, 270.0], 'max_print_height_mm': 270.0, 'printer_model': 'other-fixture'}
    assert state == {'bed_mm': [220, 220]}  # the job's stored hardware record is untouched
    assert intake_fit_flow._fit_state(state, {}) is state  # no id: the default printer
    with pytest.raises(pi.settings.SettingsError, match='gone'):
        intake_fit_flow._fit_state(state, {'printer_id': 'gone'})


def test_intake_fit_state_never_inherits_the_default_height(monkeypatch):
    # A second printer with no height must not be fit-checked against the
    # default printer's height (left in the copied state, or the probes'
    # MAX_HEIGHT_MM fallback). Validation requires a height, so a missing
    # one is a configuration error named here, not a silent default.
    from print_handy.core import prepared_intake as pi
    from print_handy.intake import fit_flow as intake_fit_flow
    monkeypatch.setattr(pi.settings, 'by_id', lambda printer_id, data=None: {'id': printer_id, 'model': 'other-fixture'})
    monkeypatch.setattr(pi.settings, 'default_printer_id', lambda data=None: 'first')
    monkeypatch.setattr(pi.settings, 'view_for', lambda printer_id, data=None: {
        'printer': {'bed_mm': [270, 270], 'max_print_height_mm': None}})
    state = {'bed_mm': [220, 220], 'max_print_height_mm': 220}
    with pytest.raises(pi.settings.SettingsError, match='second.*max_print_height_mm'):
        intake_fit_flow._fit_state(state, {'printer_id': 'second'})
    assert state['max_print_height_mm'] == 220  # the stored state is untouched


def test_every_printer_view_carries_its_own_height():
    # The guarantee the fit probes rely on: every registered model's
    # defaults name a positive build height.
    from print_handy import printers
    for key, model in printers.MODELS.items():
        height = model.defaults().get('printer', {}).get('max_print_height_mm')
        assert height is not None and float(height) > 0, key


def test_default_printer_fit_uses_config_not_stale_hardware(monkeypatch):
    from print_handy.intake import fit_flow
    monkeypatch.setattr(fit_flow.settings, 'by_id', lambda printer_id, data=None: {
        'id': printer_id, 'model': 'fixture'})
    monkeypatch.setattr(fit_flow.settings, 'default_printer_id', lambda data=None: 'first')
    monkeypatch.setattr(fit_flow.settings, 'view_for', lambda printer_id, data=None: {
        'printer': {'bed_mm': [260, 190], 'max_print_height_mm': 175}})
    hardware = {'bed_mm': [220, 220], 'max_print_height_mm': 220,
                'filament_slots': {'1': {'material': 'PLA'}}}
    state = fit_flow._fit_state(hardware, {'printer_id': 'first'})
    assert state['bed_mm'] == [260, 190]
    assert state['max_print_height_mm'] == 175
    assert state['filament_slots'] == hardware['filament_slots']
    assert hardware['bed_mm'] == [220, 220]


def test_intake_fit_state_keeps_the_default_printers_own_geometry(monkeypatch):
    from print_handy.core import prepared_intake as pi
    from print_handy.intake import fit_flow as intake_fit_flow
    monkeypatch.setattr(pi.settings, 'by_id', lambda printer_id, data=None: {'id': printer_id, 'model': 'ad5x'})
    monkeypatch.setattr(pi.settings, 'default_printer_id', lambda data=None: 'first')
    monkeypatch.setattr(pi.settings, 'view_for', lambda *a, **k: {
        'printer': {'bed_mm': [220, 220], 'max_print_height_mm': 220}})
    state = {'bed_mm': [220, 220]}
    assert intake_fit_flow._fit_state(state, {'printer_id': 'first'}) == {
        'bed_mm': [220, 220], 'max_print_height_mm': 220, 'printer_model': 'ad5x'}


def test_split_planner_unknown_job_model_does_not_drop_exclusions():
    from print_handy.core import split_fit
    with pytest.raises(RuntimeError, match='cannot resolve.*exclusion'):
        split_fit._declared_exclusions({'printer_model': 'unknown-fixture-model'})


def test_split_planner_reads_the_job_printers_exclusions(monkeypatch):
    # The per-part fit and the 100% split planner run in the intake worker too:
    # they take the job printer's exclusion from the state, like the Orca probe.
    from print_handy.core import split_fit
    a1_mini_like = ((0, 0), (18, 0), (18, 28), (0, 28))
    _two_models(monkeypatch, (), a1_mini_like)
    assert split_fit._declared_exclusions({'printer_model': 'other-fixture'}) == \
        split_fit._exclusion_rectangles(list(a1_mini_like))
    assert split_fit._declared_exclusions({}) == []  # the default printer declares none
    _two_models(monkeypatch, a1_mini_like, ())
    assert split_fit._declared_exclusions({'printer_model': 'other-fixture'}) == []


def test_intake_split_planner_receives_xy_and_height():
    import ast
    import inspect
    from print_handy.core import prepared_intake as pi

    tree = ast.parse(inspect.getsource(pi))
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == '_heavy'
             and node.args and isinstance(node.args[0], ast.Attribute)
             and node.args[0].attr == 'split_plan_100']
    assert len(calls) == 1
    bed = calls[0].args[2]
    # No scalar X bed: the call must pass the full pair without integer truncation.
    assert not isinstance(bed, ast.Call) or getattr(bed.func, 'id', None) != 'int'
    assert any(keyword.arg == 'height' for keyword in calls[0].keywords)


def test_every_intake_fit_probe_gets_the_job_printer_state():
    # #1232 moved four probes onto fit_state; the inch-size search, the rotations and
    # smaller-sizes search and the 100% split planner still read the default printer's
    # exclusions through the plain state. Every fit probe call takes fit_state.
    import ast
    import inspect
    from print_handy.core import prepared_intake as pi
    probes = {('orca_adapter', 'orca_plate_capacity'), ('orca_adapter', 'largest_fitting_scale'),
              ('orca_adapter', 'largest_fitting_fraction'), ('orca_adapter', 'fit_options'),
              ('split_fit', 'split_plan_100')}
    seen = []
    for node in ast.walk(ast.parse(inspect.getsource(pi))):
        if not (isinstance(node, ast.Call) and getattr(node.func, 'id', None) == '_heavy' and node.args):
            continue
        func = node.args[0]
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                and (func.value.id, func.attr) in probes):
            continue
        args = [*node.args[1:], *(k.value for k in node.keywords)]
        # The state handed over as the probe's printer state; `state.get('bed_mm')` for the
        # bed size is the same either way and is not counted.
        attr_owners = {id(n.value) for arg in args for n in ast.walk(arg) if isinstance(n, ast.Attribute)}
        names = {n.id for arg in args for n in ast.walk(arg)
                 if isinstance(n, ast.Name) and id(n) not in attr_owners}
        seen.append(func.attr)
        assert 'fit_state' in names and 'state' not in names, f'{func.attr} probe at line {node.lineno}'
    assert {'fit_options', 'largest_fitting_fraction', 'split_plan_100', 'orca_plate_capacity'} <= set(seen)


def test_lone_authored_copy_is_probed_centered_like_the_slice(tmp_path, monkeypatch):
    """#1911: a 3MF laid out for a 256 mm bed kept its off-center position in the probe.

    Orca's --arrange leaves one object where it is, so the probe judged a part
    the slice would center (and print) against its authored position: 101.6 x
    203.2 mm at Y 20.6 to 223.8 failed a 220 mm bed and was stood on end.
    """
    templates = tmp_path / 'templates'
    templates.mkdir()
    for name in ('machine', 'process', 'filament'):
        (templates / f'{name}.json').write_text('{}')
    monkeypatch.setattr(oa, 'TEMPLATES', templates)
    monkeypatch.setattr(oa, '_fit_exclusion_polygon', lambda state=None: ())
    monkeypatch.setattr(oa, '_footprint', lambda *a: (
        [(76.8, 20.6), (178.4, 20.6), (178.4, 223.8), (76.8, 223.8)], 0.0, 61.0))
    placed = {}

    def spawn(cmd, timeout, cwd):
        # Like Orca with one object: wherever the STL puts it is where it stays.
        import struct as _struct
        data = open(cmd[-1], 'rb').read()
        count = _struct.unpack('<I', data[80:84])[0]
        xs, ys = [], []
        for i in range(count):
            vals = _struct.unpack('<12f', data[84 + 50 * i:84 + 50 * i + 48])
            xs += vals[3::3]
            ys += vals[4::3]
        placed['bounds'] = [(min(xs), max(xs)), (min(ys), max(ys)), (0, 61)]
        with zipfile.ZipFile(cwd / 'probe.3mf', 'w') as archive:
            archive.writestr('Metadata/model_settings.config',
                             '<config><plate><metadata key="plater_id" value="1"/></plate></config>')
        return SimpleNamespace(returncode=0, stderr='', stdout='')

    monkeypatch.setattr(oa, '_spawn_slicer', spawn)
    monkeypatch.setattr(oa, 'export_geometry', lambda *a: {'build_bounds_mm': placed['bounds']})
    state = {'bed_mm': [220, 220], 'max_print_height_mm': 220,
             'resolved_retraction_mm': [0], 'resolved_hop_types': ['Normal Lift']}
    assert oa.orca_plate_capacity(tmp_path / 'part.stl', state, scale=1.0, copy_limit=1) == 1
    (x0, x1), (y0, y1), _ = placed['bounds']
    assert abs((x0 + x1) / 2 - 110) < 0.01 and abs((y0 + y1) / 2 - 110) < 0.01


def test_authored_pose_probe_never_lets_orca_turn_the_part(probe):
    """A 231.3 x 74.3 x 85.5 mm MakerWorld part was judged to fit a 220 mm bed.

    The capacity probe passed --allow-rotations, so Orca's arrange turned the
    part about 45 degrees and reported one copy. The slice never applies that
    turn: it centers the authored pose and its volume check refused the model.
    The authored-pose probe must judge the pose the slice prints; fit_options
    finds the turn and records it as an exact rotation.
    """
    source, _ = probe
    commands = []
    spawn = oa._spawn_slicer

    def record(cmd, timeout, cwd):
        commands.append(cmd)
        return spawn(cmd, timeout, cwd)

    oa._spawn_slicer = record
    try:
        state = {'bed_mm': [220, 220], 'max_print_height_mm': 220}
        oa.orca_plate_capacity(source, state, copy_limit=1)
        oa.orca_plate_capacity(source, state, copy_limit=16)
    finally:
        oa._spawn_slicer = spawn
    assert commands
    assert all('--allow-rotations' not in cmd for cmd in commands)
    # An explicit opt-in still reaches Orca.
    commands.clear()
    oa._spawn_slicer = record
    try:
        oa.orca_plate_capacity(source, {'bed_mm': [220, 220], 'max_print_height_mm': 220},
                               copy_limit=1, allow_rotations=True)
    finally:
        oa._spawn_slicer = spawn
    assert any('--allow-rotations' in cmd for cmd in commands)
