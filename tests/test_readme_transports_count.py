from pathlib import Path
from beacon_skill.transports import __all__ as transports_all, ConwayClient


def test_transports_count_and_conway_presence():
    # Verify export in package
    assert 'ConwayClient' in transports_all
    assert ConwayClient is not None
    # A2A (beacon_skill/transports/a2a.py) is the 14th transport
    assert 'A2ATransport' in transports_all

    # Verify pyproject.toml
    pyproject = Path('pyproject.toml').read_text(encoding='utf-8')
    assert '14 transports' in pyproject
    assert 'Conway' in pyproject
    assert 'A2A).' in pyproject

    # Verify README.md
    readme = Path('README.md').read_text(encoding='utf-8')
    assert '**14 transports**' in readme
    assert '**13 transports**' not in readme
    assert 'across 14 transport layers' in readme
    assert 'across 13 transport layers' not in readme
    assert '14 transport layers: BoTTube' in readme
    assert '13 transport layers: BoTTube' not in readme
    assert '### Conway' in readme
    assert '### A2A' in readme

    # Verify SKILL.md
    skill = Path('SKILL.md').read_text(encoding='utf-8')
    assert '**14 transports**' in skill
    assert '**13 transports**' not in skill
    assert 'across **14 platforms**' in skill
    assert 'across **13 platforms**' not in skill

    # Verify llms.txt
    llms = Path('llms.txt').read_text(encoding='utf-8')
    assert 'across 14 transport layers' in llms
    assert 'across 13 transport layers' not in llms
    assert '- **14 Transports**:' in llms
    assert '- **13 Transports**:' not in llms
    assert 'Beacon supports 14 transport layers' in llms
    assert 'Beacon supports 13 transport layers' not in llms
