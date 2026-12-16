"""An error hidden on the baseline by another error of the same file is not caused by the fix."""
from kfix.verify import UNMASKED, VerifyResult, compare_to_baseline, tag

BASE = ['ERROR Compile error for time_limit_exceeded/skyvn97_large_output.cpp (C++):\n  x.cpp:3: assert not declared',
        'ERROR Compile error for accepted/skyvn97.cpp (C++):\n  ...']


def test_printerscheduling_output_limit_is_unmasked():
    now = ['ERROR time_limit_exceeded/skyvn97_large_output.cpp (C++) got OLE [output (168.0 MiB) exceeds output limit (10 MiB)]']
    assert compare_to_baseline(now, '/p', BASE, '/b') == [UNMASKED]
    assert tag(UNMASKED).startswith('[pre-existing')


def test_same_error_is_preexisting_and_other_file_is_new():
    now = ['ERROR Compile error for accepted/skyvn97.cpp (C++):\n  ...',
           'ERROR wrong_answer/other.cpp (C++) got AC [CPU 0.01s]']
    assert compare_to_baseline(now, '/p', BASE, '/b') == [True, False]


def test_unmasked_is_overridable():
    vr = VerifyResult(name='vp', returncode=1, n_errors=1, errors=['ERROR x'], preexisting=[UNMASKED])
    assert vr.only_preexisting
