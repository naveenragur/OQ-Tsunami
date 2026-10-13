from pathlib import Path

from oq_tsunami_ext.patcher import apply_patches, patch_status


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _minimal_engine(tmp_path):
    root = tmp_path / "oq-engine"
    (root / "openquake").mkdir(parents=True)
    _write(root / "openquake/hazardlib/imt.py", "def PGA():\n    return IMT('PGA')\n")
    _write(
        root / "openquake/commonlib/oqvalidation.py",
        "if imt.startswith(('AvgSA', 'PGA', 'PGV', 'SA', 'MMI', 'LSD')):\n"
        "    pass\n",
    )
    _write(
        root / "openquake/calculators/base.py",
        """            elif not oq.discard_assets:  # raise an error
                self.datastore['assetcol'] = self.assetcol
                raise RuntimeError(
                    '%d assets were discarded; use `oq show discarded` to'
                    ' show them and `oq plot_assets` to plot them' %
                    len(discarded))
""",
    )
    _write(
        root / "openquake/baselib/workerpool.py",
        """                    elif cmd == 'run_jobs':
                        pik = os.path.join(self.calc_dir, 'jobs.pik')
                        lst = ['python', '-m', 'openquake.engine.engine', pik]
                        subprocess.Popen(lst)
                        ctrlsock.send("started %d" % self.job_id)
""",
    )
    _write(root / "openquake/calculators/postrisk/__init__.py", "")
    _write(
        root / "openquake/calculators/post_risk.py",
        """        if not ok:  # the hazard is to small
            return
        oq = self.oqparam
""",
    )
    return root


def test_status_detects_missing_and_present_patches(tmp_path):
    root = _minimal_engine(tmp_path)

    assert not any(status.present for status in patch_status(root))

    statuses = apply_patches(root)
    assert all(status.present for status in statuses)


def test_apply_is_idempotent(tmp_path):
    root = _minimal_engine(tmp_path)

    apply_patches(root)
    before = {
        path.relative_to(root): path.read_text(encoding="utf-8")
        for path in root.rglob("*.py")
    }
    apply_patches(root)
    after = {
        path.relative_to(root): path.read_text(encoding="utf-8")
        for path in root.rglob("*.py")
    }

    assert after == before
