from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import subprocess
import sys


POSTRISK_TSUNAMI = '''"""OQ-Tsunami post-risk integration.

This file is installed by the oq-tsunami patch tool. The implementation lives
in oq_tsunami_ext.native so the patch applied to OpenQuake stays minimal.
"""

# OQ_TSUNAMI_POSTRISK


def main(*args, **kwargs):
    from oq_tsunami_ext.native import main as _main
    return _main(*args, **kwargs)
'''


@dataclass(frozen=True)
class PatchStatus:
    name: str
    present: bool
    detail: str


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, text: str):
    path.write_text(text, encoding="utf-8")


def _require_engine(root: Path) -> Path:
    root = root.expanduser().resolve()
    if not (root / "openquake").is_dir():
        raise FileNotFoundError(f"{root} does not look like an oq-engine checkout")
    return root


def patch_status(oq_engine: Path) -> list[PatchStatus]:
    root = _require_engine(oq_engine)
    checks = []
    checks.append(_status_file_contains(
        root / "openquake/hazardlib/imt.py",
        "FLOWDEPTH IMT",
        "def FLOWDEPTH("))
    checks.append(_status_file_contains(
        root / "openquake/commonlib/oqvalidation.py",
        "FLOWDEPTH primary IMT validation",
        "'FLOWDEPTH'"))
    checks.append(_status_file_contains(
        root / "openquake/calculators/base.py",
        "Imported-GMF discarded assets override",
        "imported GMF site collection"))
    checks.append(_status_file_contains(
        root / "openquake/baselib/workerpool.py",
        "Slurm jobs.pik wait",
        "deadline = time.time() + 60"))
    checks.append(_status_file_contains(
        root / "openquake/calculators/postrisk/tsunami.py",
        "Tsunami postrisk module",
        "OQ_TSUNAMI_POSTRISK"))
    checks.append(_status_file_contains(
        root / "openquake/calculators/postrisk/__init__.py",
        "Tsunami postrisk export",
        "from . import tsunami"))
    checks.append(_status_file_contains(
        root / "openquake/calculators/post_risk.py",
        "Postrisk hook on skipped native curves",
        "OQ_TSUNAMI_POSTRISK_EARLY_HOOK"))
    return checks


def _status_file_contains(path: Path, name: str, needle: str) -> PatchStatus:
    if not path.exists():
        return PatchStatus(name, False, f"missing {path}")
    text = _read(path)
    return PatchStatus(
        name,
        needle in text,
        "present" if needle in text else "missing",
    )


def apply_patches(oq_engine: Path) -> list[PatchStatus]:
    root = _require_engine(oq_engine)
    _patch_imt(root)
    _patch_oqvalidation(root)
    _patch_base_read_exposure(root)
    _patch_workerpool(root)
    _patch_postrisk(root)
    _patch_post_risk_early_hook(root)
    return patch_status(root)


def verify_patches(oq_engine: Path) -> list[str]:
    root = _require_engine(oq_engine)
    files = [
        root / "openquake/hazardlib/imt.py",
        root / "openquake/commonlib/oqvalidation.py",
        root / "openquake/calculators/base.py",
        root / "openquake/baselib/workerpool.py",
        root / "openquake/calculators/postrisk/__init__.py",
        root / "openquake/calculators/postrisk/tsunami.py",
        root / "openquake/calculators/post_risk.py",
    ]
    subprocess.run(
        [sys.executable, "-m", "py_compile", *map(str, files)],
        cwd=root,
        check=True,
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from openquake.hazardlib import imt; "
                "assert hasattr(imt, 'FLOWDEPTH'); "
                "from openquake.calculators import postrisk; "
                "assert hasattr(postrisk, 'tsunami'); "
                "assert hasattr(postrisk.tsunami, 'main')"
            ),
        ],
        cwd=root,
        env=env,
        check=True,
    )
    return ["compiled patched files", "imported FLOWDEPTH", "imported postrisk.tsunami"]


def _patch_imt(root: Path):
    path = root / "openquake/hazardlib/imt.py"
    text = _read(path)
    if "def FLOWDEPTH(" in text:
        return
    addition = '''

def FLOWDEPTH():
    """Tsunami inundation flow depth.

    This is intended for imported-GMF risk workflows, not for GMPE-based hazard.
    """
    return IMT('FLOWDEPTH')
'''
    _write(path, text.rstrip() + addition + "\n")


def _patch_oqvalidation(root: Path):
    path = root / "openquake/commonlib/oqvalidation.py"
    text = _read(path)
    if "'FLOWDEPTH'" in text:
        return
    old = "if imt.startswith(('AvgSA', 'PGA', 'PGV', 'SA', 'MMI', 'LSD')):"
    new = (
        "if imt.startswith(('AvgSA', 'PGA', 'PGV', 'SA', 'MMI', 'LSD',\n"
        "                               'FLOWDEPTH')):"
    )
    if old not in text:
        raise RuntimeError(f"Could not find primary IMT allowlist in {path}")
    _write(path, text.replace(old, new))


def _patch_base_read_exposure(root: Path):
    path = root / "openquake/calculators/base.py"
    text = _read(path)
    if "imported GMF site collection" in text:
        return
    old = """            elif not oq.discard_assets:  # raise an error
                self.datastore['assetcol'] = self.assetcol
                raise RuntimeError(
                    '%d assets were discarded; use `oq show discarded` to'
                    ' show them and `oq plot_assets` to plot them' %
                    len(discarded))
"""
    new = """            elif not oq.discard_assets:  # raise an error
                self.datastore['assetcol'] = self.assetcol
                if 'gmfs' in oq.inputs:
                    logging.info(
                        '%d assets were discarded because outside the '
                        'imported GMF site collection; use `oq show '
                        'discarded` to show them and `oq plot_assets` to '
                        'plot them' % len(discarded))
                    return exposure
                raise RuntimeError(
                    '%d assets were discarded; use `oq show discarded` to'
                    ' show them and `oq plot_assets` to plot them' %
                    len(discarded))
"""
    if old not in text:
        raise RuntimeError(f"Could not find discarded-assets block in {path}")
    _write(path, text.replace(old, new))


def _patch_workerpool(root: Path):
    path = root / "openquake/baselib/workerpool.py"
    text = _read(path)
    if "deadline = time.time() + 60" in text and "sys.executable" in text:
        return
    old = """                    elif cmd == 'run_jobs':
                        pik = os.path.join(self.calc_dir, 'jobs.pik')
                        lst = ['python', '-m', 'openquake.engine.engine', pik]
                        subprocess.Popen(lst)
                        ctrlsock.send("started %d" % self.job_id)
"""
    new = """                    elif cmd == 'run_jobs':
                        pik = os.path.join(self.calc_dir, 'jobs.pik')
                        deadline = time.time() + 60
                        while (not os.path.exists(pik) or
                               os.path.getsize(pik) == 0):
                            if time.time() > deadline:
                                ctrlsock.send(f'missing {pik}')
                                break
                            time.sleep(0.5)
                        else:
                            lst = [sys.executable, '-m',
                                   'openquake.engine.engine', pik]
                            subprocess.Popen(lst)
                            ctrlsock.send("started %d" % self.job_id)
                            continue
"""
    if old not in text:
        raise RuntimeError(f"Could not find run_jobs block in {path}")
    _write(path, text.replace(old, new))


def _patch_postrisk(root: Path):
    module = root / "openquake/calculators/postrisk/tsunami.py"
    if not module.exists() or "OQ_TSUNAMI_POSTRISK" not in _read(module):
        _write(module, POSTRISK_TSUNAMI)

    init = root / "openquake/calculators/postrisk/__init__.py"
    text = _read(init)
    line = "from . import tsunami  # noqa: F401"
    if "from . import tsunami" not in text:
        _write(init, text.rstrip() + ("\n" if text.strip() else "") + line + "\n")


def _patch_post_risk_early_hook(root: Path):
    path = root / "openquake/calculators/post_risk.py"
    text = _read(path)
    if "OQ_TSUNAMI_POSTRISK_EARLY_HOOK" in text:
        return
    old = """        if not ok:  # the hazard is to small
            return
        oq = self.oqparam
"""
    new = """        oq = self.oqparam
        if not ok:  # the hazard is to small
            if oq.postrisk_func:
                # OQ_TSUNAMI_POSTRISK_EARLY_HOOK
                modname, funcname = oq.postrisk_func.rsplit('.', 1)
                mod = getattr(postrisk, modname)
                func = getattr(mod, funcname)
                with self._monitor(oq.postrisk_func, measuremem=True):
                    func(self.datastore, **oq.postrisk_args)
            return
"""
    if old not in text:
        raise RuntimeError(f"Could not find post_risk early-return block in {path}")
    _write(path, text.replace(old, new))
