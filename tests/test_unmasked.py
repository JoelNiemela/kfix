"""An error hidden on the baseline by another error of the same file is not caused by the fix."""
from kfix.verify import UNMASKED, VerifyResult, compare_to_baseline, tag

BASE = ['ERROR Compile error for time_limit_exceeded/skyvn97_large_output.cpp (C++):\n  x.cpp:3: assert not declared',
        'ERROR Compile error for accepted/skyvn97.cpp (C++):\n  ...']


def test_printerscheduling_output_limit_is_unmasked():
    now = ['ERROR time_limit_exceeded/skyvn97_large_output.cpp (C++) got OLE [output (168.0 MiB) exceeds output limit (10 MiB)]']
    assert compare_to_baseline(now, '/p', BASE, '/b') == [UNMASKED]
    assert tag(UNMASKED) == '[masked: possibly pre-existing] '


def test_same_error_is_preexisting_and_other_file_is_new():
    now = ['ERROR Compile error for accepted/skyvn97.cpp (C++):\n  ...',
           'ERROR wrong_answer/other.cpp (C++) got AC [CPU 0.01s]']
    assert compare_to_baseline(now, '/p', BASE, '/b') == [True, False]


def test_unmasked_is_overridable():
    vr = VerifyResult(name='vp', returncode=1, n_errors=1, errors=['ERROR x'], preexisting=[UNMASKED])
    assert vr.only_preexisting


def test_package_error_hidden_by_broken_grader_is_unmasked():
    """regskylt: grader.py failed to compile on origin, which hid 'No secret data provided'."""
    base = ['ERROR Directories are not allowed as attachments (/b/attachments/cpp is a directory)',
            'ERROR Compile error for grader.py (Python 3 (w/PyPy3)):\n  print x']
    now = ['ERROR Directories are not allowed as attachments (/p/attachments/cpp is a directory)',
           'ERROR No secret data provided']
    assert compare_to_baseline(now, '/p', base, '/b') == [True, UNMASKED]


def test_package_error_without_a_broken_gate_is_new():
    base = ['ERROR Compile error for accepted/x.cpp (C++):\n  ...']
    assert compare_to_baseline(['ERROR No secret data provided'], '/p', base, '/b') == [False]


def test_masked_errors_listed_for_the_push_confirm():
    from kfix.jobs import Job
    from kfix.pipeline import Pipeline
    vr = VerifyResult(name='vp', returncode=1, n_errors=2, errors=['ERROR a\n  detail', 'ERROR b'],
                      preexisting=[True, UNMASKED])
    job = Job(problem='p', tests={'vp': vr.to_dict()})
    assert Pipeline.masked_errors(job) == ['vp: ERROR b']
