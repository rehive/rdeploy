import hashlib
import io
import json
import os
import tempfile

import pytest
import yaml
from unittest.mock import patch, MagicMock
from invoke import Context, Config

from rdeploy.tasks import (
    next_version,
    latest_version,
    latest_prerelease,
    set_project,
    set_cluster,
    set_context,
    create_namespace,
    git_release,
    upgrade,
    helm_setup,
    shell,
    manage,
    helm,
    live_image,
    upload_secrets,
    install,
)
from rdeploy.exceptions import ReleaseError, ExecuteError


@pytest.fixture
def mock_ctx():
    """Create a mock invoke Context."""
    ctx = MagicMock(spec=Context)
    ctx.run = MagicMock()
    return ctx


@pytest.fixture
def sample_settings_v3(tmp_path):
    """Create a sample v3 rdeploy.yaml config."""
    settings = {
        "version": "3",
        "configs": {
            "staging": {
                "namespace": "staging-ns",
                "project_name": "my-project",
                "kube_context": "gke_my-project_us-central1_cluster-1",
                "helm_chart": "rehive/service",
                "helm_chart_version": "0.1.0",
                "helm_values_path": "etc/helm/staging.yaml",
                "docker_image": "gcr.io/my-project/my-service:latest",
                "cloud_provider": {
                    "name": "gcp",
                    "project": "my-project",
                    "kube_cluster": "cluster-1",
                    "region": "us-central1",
                    "helm_registry": None,
                },
            }
        },
    }
    config_file = tmp_path / "rdeploy.yaml"
    config_file.write_text(yaml.dump(settings))
    return str(config_file)


@pytest.fixture
def sample_settings_v2(tmp_path):
    """Create a sample v2 rdeploy.yaml config."""
    settings = {
        "version": "2",
        "configs": {
            "staging": {
                "namespace": "staging-ns",
                "project_name": "my-project",
                "helm_chart": "rehive/service",
                "helm_chart_version": "0.1.0",
                "helm_values_path": "etc/helm/staging.yaml",
                "docker_image": "gcr.io/my-project/my-service:latest",
                "cloud_provider": {
                    "name": "gcp",
                    "project": "my-project",
                    "kube_cluster": "cluster-1",
                    "region": "us-central1",
                    "helm_registry": None,
                },
            }
        },
    }
    config_file = tmp_path / "rdeploy.yaml"
    config_file.write_text(yaml.dump(settings))
    return str(config_file)


@pytest.fixture
def sample_settings_v1(tmp_path):
    """Create a sample v1 (legacy) rdeploy.yaml config."""
    settings = {
        "version": "1",
        "configs": {
            "staging": {
                "namespace": "staging-ns",
                "project_name": "my-project",
                "cloud_project": "my-gcp-project",
                "cluster": "cluster-1",
                "cloud_zone": "europe-west1-c",
                "helm_chart": "rehive/service",
                "helm_chart_version": "0.1.0",
                "helm_values_path": "etc/helm/staging.yaml",
                "docker_image": "gcr.io/my-project/my-service:latest",
            }
        },
    }
    config_file = tmp_path / "rdeploy.yaml"
    config_file.write_text(yaml.dump(settings))
    return str(config_file)


class TestNextVersion:
    def test_patch_bump(self, mock_ctx):
        mock_ctx.run.return_value = MagicMock(stdout="v1.2.3\nv1.2.2\nv1.2.1\n")
        with patch('rdeploy.tasks.get_settings', return_value={}):
            result = next_version(mock_ctx, bump='patch')
        assert result == '1.2.4'

    def test_minor_bump(self, mock_ctx):
        mock_ctx.run.return_value = MagicMock(stdout="v1.2.3\nv1.2.2\n")
        with patch('rdeploy.tasks.get_settings', return_value={}):
            result = next_version(mock_ctx, bump='minor')
        assert result == '1.3.0'

    def test_major_bump(self, mock_ctx):
        mock_ctx.run.return_value = MagicMock(stdout="v1.2.3\nv1.2.2\n")
        with patch('rdeploy.tasks.get_settings', return_value={}):
            result = next_version(mock_ctx, bump='major')
        assert result == '2.0.0'

    def test_build_bump(self, mock_ctx):
        mock_ctx.run.return_value = MagicMock(stdout="v1.2.3\n")
        with patch('rdeploy.tasks.get_settings', return_value={}):
            result = next_version(mock_ctx, bump='build')
        assert result == '1.2.3+build.1'

    def test_patch_bump_from_zero(self, mock_ctx):
        # No tags exist - should start from 0.0.0
        mock_ctx.run.return_value = MagicMock(stdout="\n")
        result = next_version(mock_ctx, bump='patch')
        assert result == '0.0.1'

    def test_pre_patch_bump(self, mock_ctx):
        # First call: git fetch, second: git tag (for latest_version)
        # Then again for pre-release check
        mock_ctx.run.side_effect = [
            MagicMock(),  # git fetch for latest_version
            MagicMock(stdout="v1.2.3\n"),  # git tag for latest_version
            MagicMock(),  # git fetch for latest_prerelease
            MagicMock(stdout="\n"),  # git tag for latest_prerelease (no match)
        ]
        result = next_version(mock_ctx, bump='pre-patch')
        assert result == '1.2.4-rc.1'

    def test_pre_patch_bump_with_existing_prerelease(self, mock_ctx):
        mock_ctx.run.side_effect = [
            MagicMock(),  # git fetch for latest_version
            MagicMock(stdout="v1.2.3\n"),  # git tag for latest_version
            MagicMock(),  # git fetch for latest_prerelease
            MagicMock(stdout="v1.2.4-rc.1\n"),  # existing pre-release
        ]
        result = next_version(mock_ctx, bump='pre-patch')
        assert result == '1.2.4-rc.2'


class TestLatestVersion:
    def test_finds_latest_tag(self, mock_ctx):
        mock_ctx.run.side_effect = [
            MagicMock(),  # git fetch --tags
            MagicMock(stdout="v2.1.0\nv2.0.0\nv1.9.0\n"),  # git tag --sort
        ]
        result = latest_version(mock_ctx)
        assert result == '2.1.0'

    def test_strips_v_prefix(self, mock_ctx):
        mock_ctx.run.side_effect = [
            MagicMock(),
            MagicMock(stdout="v1.0.0\n"),
        ]
        result = latest_version(mock_ctx)
        assert result == '1.0.0'

    def test_handles_no_v_prefix(self, mock_ctx):
        mock_ctx.run.side_effect = [
            MagicMock(),
            MagicMock(stdout="1.0.0\n"),
        ]
        result = latest_version(mock_ctx)
        assert result == '1.0.0'

    def test_raises_on_no_tags(self, mock_ctx):
        mock_ctx.run.side_effect = [
            MagicMock(),
            MagicMock(stdout="\n"),
        ]
        with pytest.raises(ReleaseError, match="No valid semver tags"):
            latest_version(mock_ctx)

    def test_ignores_non_semver_tags(self, mock_ctx):
        mock_ctx.run.side_effect = [
            MagicMock(),
            MagicMock(stdout="release-candidate\nfoo-bar\nv1.5.0\n"),
        ]
        result = latest_version(mock_ctx)
        assert result == '1.5.0'


class TestSetProject:
    def test_v2_gcp(self, mock_ctx, sample_settings_v2):
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v2))):
            set_project(mock_ctx, 'staging')
        mock_ctx.run.assert_called_once()
        call_args = mock_ctx.run.call_args[0][0]
        assert 'gcloud config set project my-project' in call_args

    def test_v1_legacy(self, mock_ctx, sample_settings_v1):
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v1))):
            set_project(mock_ctx, 'staging')
        mock_ctx.run.assert_called_once()
        call_args = mock_ctx.run.call_args[0][0]
        assert 'gcloud config set project my-gcp-project' in call_args


class TestSetContext:
    def test_v3_with_kube_context(self, mock_ctx, sample_settings_v3):
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            set_context(mock_ctx, 'staging')
        assert mock_ctx.run.call_count == 2
        first_call = mock_ctx.run.call_args_list[0][0][0]
        assert 'kubectl config use-context gke_my-project_us-central1_cluster-1' in first_call

    def test_v2_gcp(self, mock_ctx, sample_settings_v2):
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v2))):
            set_context(mock_ctx, 'staging')
        assert mock_ctx.run.call_count == 2
        first_call = mock_ctx.run.call_args_list[0][0][0]
        assert 'kubectl config use-context' in first_call
        assert 'gcp_my-project_cluster-1_us-central1' in first_call

    def test_v1_legacy(self, mock_ctx, sample_settings_v1):
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v1))):
            set_context(mock_ctx, 'staging')
        assert mock_ctx.run.call_count == 2
        first_call = mock_ctx.run.call_args_list[0][0][0]
        assert 'gcp_my-gcp-project_cluster-1_europe-west1-c' in first_call

    def test_v2_non_gcp_provider_exits(self, mock_ctx, sample_settings_v2):
        settings = yaml.safe_load(open(sample_settings_v2))
        settings['configs']['staging']['cloud_provider']['name'] = 'azure'
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with pytest.raises(SystemExit, match="Unsupported cloud provider: azure"):
                set_context(mock_ctx, 'staging')


class TestSetCluster:
    def test_v2_non_gcp_provider_exits(self, mock_ctx, sample_settings_v2):
        settings = yaml.safe_load(open(sample_settings_v2))
        settings['configs']['staging']['cloud_provider']['name'] = 'azure'
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with pytest.raises(SystemExit, match="Unsupported cloud provider: azure"):
                set_cluster(mock_ctx, 'staging')

    def test_v2_missing_zone_and_region_exits(self, mock_ctx, sample_settings_v2):
        settings = yaml.safe_load(open(sample_settings_v2))
        del settings['configs']['staging']['cloud_provider']['region']
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with pytest.raises(SystemExit, match="'zone' or 'region'"):
                set_cluster(mock_ctx, 'staging')


class TestCreateNamespace:
    def test_creates_namespace(self, mock_ctx, sample_settings_v3):
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                create_namespace(mock_ctx, 'staging')
        mock_ctx.run.assert_called_once()
        call_args = mock_ctx.run.call_args[0][0]
        assert call_args == ('kubectl --context gke_my-project_us-central1_cluster-1'
                             ' create namespace staging-ns')


class TestHelmSetup:
    # The downloads and extraction are mocked so nothing is fetched or
    # extracted.
    ARCHIVE = b'helm archive'

    @pytest.fixture
    def archive(self, tmp_path):
        path = tmp_path / 'helm.tgz'
        path.write_bytes(self.ARCHIVE)
        return str(path)

    @staticmethod
    def checksum(content):
        # Helm's .sha256 files hold the bare hash, with or without a newline.
        return io.BytesIO(hashlib.sha256(content).hexdigest().encode() + b'\n')

    @staticmethod
    def settings():
        return {
            "configs": {
                "staging": {
                    "helm_version": "3.12.0",
                    "use_system_helm": False,
                    "cloud_provider": {"name": "gcp", "helm_registry": None},
                }
            }
        }

    @pytest.mark.parametrize("sys_platform,machine,os_string", [
        ("darwin", "arm64", "darwin-arm64"),
        ("darwin", "x86_64", "darwin-amd64"),
        ("linux", "aarch64", "linux-arm64"),
        ("linux", "x86_64", "linux-amd64"),
    ])
    def test_download_url_matches_helm_bin(self, mock_ctx, archive, sys_platform, machine, os_string):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=self.settings()), \
                patch('rdeploy.utils.platform', sys_platform), \
                patch('rdeploy.tasks.sys.platform', sys_platform), \
                patch('rdeploy.utils.py_platform.machine', return_value=machine), \
                patch('rdeploy.tasks.urllib.request.urlretrieve', return_value=(archive, None)) as mock_retrieve, \
                patch('rdeploy.tasks.urllib.request.urlopen',
                      return_value=self.checksum(self.ARCHIVE)) as mock_urlopen, \
                patch('rdeploy.tasks.tarfile.open') as mock_tar_open:
            helm_setup(mock_ctx, 'staging')

        mock_retrieve.assert_called_once_with(
            'https://get.helm.sh/helm-v3.12.0-{}.tar.gz'.format(os_string), filename=None)
        mock_urlopen.assert_called_once_with(
            'https://get.helm.sh/helm-v3.12.0-{}.tar.gz.sha256'.format(os_string))
        mock_tar_open.return_value.extractall.assert_called_once_with('./opt/helm-v3.12.0')
        version_call = mock_ctx.run.call_args_list[0][0][0]
        assert version_call == 'opt/helm-v3.12.0/{}/helm version'.format(os_string)
        repo_call = mock_ctx.run.call_args_list[1][0][0]
        assert repo_call.startswith('opt/helm-v3.12.0/{}/helm '.format(os_string))

    def test_fails_when_binary_cannot_run(self, mock_ctx, archive, capsys):
        mock_ctx.run.return_value = MagicMock(
            failed=True, stdout='', stderr='bash: opt/helm-v3.12.0/darwin-amd64/helm: Bad CPU type in executable\n')
        with patch('rdeploy.tasks.get_settings', return_value=self.settings()), \
                patch('rdeploy.utils.platform', 'darwin'), \
                patch('rdeploy.tasks.sys.platform', 'darwin'), \
                patch('rdeploy.utils.py_platform.machine', return_value='x86_64'), \
                patch('rdeploy.tasks.urllib.request.urlretrieve', return_value=(archive, None)), \
                patch('rdeploy.tasks.urllib.request.urlopen', return_value=self.checksum(self.ARCHIVE)), \
                patch('rdeploy.tasks.tarfile.open'):
            with pytest.raises(ExecuteError, match='Bad CPU type'):
                helm_setup(mock_ctx, 'staging')

        # Stops before adding repos and never reports success.
        mock_ctx.run.assert_called_once()
        assert 'Successfully installed' not in capsys.readouterr().out

    def test_checksum_mismatch_extracts_nothing(self, mock_ctx, archive):
        with patch('rdeploy.tasks.get_settings', return_value=self.settings()), \
                patch('rdeploy.utils.platform', 'linux'), \
                patch('rdeploy.tasks.sys.platform', 'linux'), \
                patch('rdeploy.utils.py_platform.machine', return_value='x86_64'), \
                patch('rdeploy.tasks.urllib.request.urlretrieve', return_value=(archive, None)), \
                patch('rdeploy.tasks.urllib.request.urlopen', return_value=self.checksum(b'other')), \
                patch('rdeploy.tasks.tarfile.open') as mock_tar_open:
            with pytest.raises(ExecuteError, match='Checksum mismatch'):
                helm_setup(mock_ctx, 'staging')

        mock_tar_open.assert_not_called()
        mock_ctx.run.assert_not_called()


class TestUpgrade:
    # _watch_rollout is patched in every test so the progress watcher thread
    # never shells out to a real kubectl (and whatever cluster the local
    # kubeconfig points at) during unit tests.

    def test_atomic_by_default(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout'):
                    upgrade(mock_ctx, 'staging', tag='1.2.3')
        call_args = mock_ctx.run.call_args[0][0]
        assert 'helm upgrade my-project' in call_args
        assert '--set image.tag=1.2.3' in call_args
        assert '--atomic --timeout 15m' in call_args

    def test_custom_timeout(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout'):
                    upgrade(mock_ctx, 'staging', tag='1.2.3', timeout='15m')
        call_args = mock_ctx.run.call_args[0][0]
        assert '--atomic --timeout 15m' in call_args

    def test_no_atomic_opt_out(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout'):
                    upgrade(mock_ctx, 'staging', tag='1.2.3', atomic=False)
        call_args = mock_ctx.run.call_args[0][0]
        assert '--atomic' not in call_args
        assert '--timeout' not in call_args

    def test_failed_upgrade_exits_with_rollback_message(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=True)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout'):
                    with pytest.raises(SystemExit, match='rolled the release back'):
                        upgrade(mock_ctx, 'staging', tag='1.2.3')

    def test_failed_non_atomic_upgrade_exits(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=True)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout'):
                    with pytest.raises(SystemExit, match='failed') as exc_info:
                        upgrade(mock_ctx, 'staging', tag='1.2.3', atomic=False)
        assert 'rolled the release back' not in str(exc_info.value)

    def test_progress_watcher_runs_for_atomic_upgrade(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout') as mock_watch:
                    upgrade(mock_ctx, 'staging', tag='1.2.3')
        # The watcher thread is joined in upgrade()'s finally, so by the time
        # upgrade returns the (mocked) watcher must have been invoked.
        assert mock_watch.called

    def test_no_progress_opt_out(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout') as mock_watch:
                    upgrade(mock_ctx, 'staging', tag='1.2.3', progress=False)
        assert not mock_watch.called

    def test_no_atomic_skips_progress_watcher(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout') as mock_watch:
                    upgrade(mock_ctx, 'staging', tag='1.2.3', atomic=False)
        assert not mock_watch.called

    def test_watcher_stopped_even_when_upgrade_fails(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=True)
        with patch('rdeploy.tasks.get_settings', return_value=yaml.safe_load(open(sample_settings_v3))):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout') as mock_watch:
                    with pytest.raises(SystemExit):
                        upgrade(mock_ctx, 'staging', tag='1.2.3')
        # The stop event handed to the watcher must be set by the finally
        # block even on the failure path.
        stop_event = mock_watch.call_args[0][0]
        assert stop_event.is_set()


class TestExplicitKubeTarget:
    """Every kubectl and helm call names the config's context and namespace,
    so a kubeconfig switched elsewhere (another terminal running kubens, say)
    can't redirect it -- including an atomic upgrade's rollback."""

    HELM_TARGET = '--kube-context gke_my-project_us-central1_cluster-1 --namespace staging-ns'
    KUBECTL_TARGET = '--context gke_my-project_us-central1_cluster-1 --namespace staging-ns'

    def _settings(self, sample_settings_v3):
        return yaml.safe_load(open(sample_settings_v3))

    def test_upgrade_passes_target_to_helm_and_watcher(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=self._settings(sample_settings_v3)):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.tasks._watch_rollout') as mock_watch:
                    upgrade(mock_ctx, 'staging', tag='1.2.3')
        assert self.HELM_TARGET in mock_ctx.run.call_args[0][0]
        assert mock_watch.call_args[1]['kube_args'] == (
            '--context', 'gke_my-project_us-central1_cluster-1',
            '--namespace', 'staging-ns')

    def test_install_passes_target(self, mock_ctx, sample_settings_v3):
        with patch('rdeploy.tasks.get_settings', return_value=self._settings(sample_settings_v3)):
            with patch('rdeploy.tasks.set_context'):
                install(mock_ctx, 'staging')
        assert self.HELM_TARGET in mock_ctx.run.call_args[0][0]

    def test_helm_passthrough_passes_target(self, mock_ctx, sample_settings_v3):
        with patch('rdeploy.tasks.get_settings', return_value=self._settings(sample_settings_v3)):
            with patch('rdeploy.tasks.set_context'):
                helm(mock_ctx, 'staging', 'history my-project')
        assert mock_ctx.run.call_args[0][0] == 'helm {} history my-project'.format(self.HELM_TARGET)

    def test_live_image_passes_target(self, mock_ctx, sample_settings_v3):
        mock_ctx.run.return_value = MagicMock(stdout=json.dumps(
            {'spec': {'template': {'spec': {'containers': [{'image': 'img:1'}]}}}}))
        with patch('rdeploy.tasks.get_settings', return_value=self._settings(sample_settings_v3)):
            with patch('rdeploy.tasks.set_context'):
                live_image(mock_ctx, 'staging')
        assert self.KUBECTL_TARGET in mock_ctx.run.call_args[0][0]

    def test_upload_secrets_passes_target(self, mock_ctx, sample_settings_v3):
        with patch('rdeploy.tasks.get_settings', return_value=self._settings(sample_settings_v3)):
            with patch('rdeploy.tasks.set_context'):
                upload_secrets(mock_ctx, 'staging', '.env')
        commands = [call[0][0] for call in mock_ctx.run.call_args_list]
        assert len(commands) == 2
        assert all(self.KUBECTL_TARGET in command for command in commands)

    def test_shell_builds_command_for_the_config_context(self, mock_ctx, sample_settings_v3):
        with patch('rdeploy.tasks.get_settings', return_value=self._settings(sample_settings_v3)), \
                patch('rdeploy.tasks.set_context'), \
                patch('rdeploy.tasks.build_management_cmd', return_value='kubectl run management') as build, \
                patch('rdeploy.tasks.subprocess.run', return_value=MagicMock(returncode=0)):
            shell(mock_ctx, 'staging')
        assert build.call_args[1]['kube_context'] == 'gke_my-project_us-central1_cluster-1'

    def test_watcher_polls_with_target(self):
        from rdeploy.tasks import _watch_rollout
        event = MagicMock()
        event.is_set.side_effect = [False, True]
        event.wait.return_value = False
        result = MagicMock(returncode=0, stdout='NAME READY\n', stderr='')
        with patch('rdeploy.tasks.subprocess.run', return_value=result) as run:
            _watch_rollout(event, kube_args=('--context', 'ctx', '--namespace', 'ns'))
        assert run.call_args[0][0][:5] == ['kubectl', '--context', 'ctx', '--namespace', 'ns']


class TestWatchRollout:
    """Unit tests for the _watch_rollout polling loop.

    subprocess.run is always mocked -- these tests must never touch a real
    kubectl or cluster. The stop_event is either a real Event driven by the
    subprocess.run side effects or a MagicMock that makes waits instant.
    """

    TABLE_V1 = ('NAME               READY   STATUS              RESTARTS   AGE\n'
                'my-project-abc12   0/1     ContainerCreating   0          2s\n')
    TABLE_V2 = ('NAME               READY   STATUS    RESTARTS   AGE\n'
                'my-project-abc12   1/1     Running   0          30s\n')
    # Same as TABLE_V1 except the AGE column ticked over.
    TABLE_V1_AGED = ('NAME               READY   STATUS              RESTARTS   AGE\n'
                     'my-project-abc12   0/1     ContainerCreating   0          4s\n')

    @staticmethod
    def _instant_event(is_set_results):
        """A stop-event stand-in whose waits return instantly and whose
        is_set() runs through is_set_results then stays True."""
        event = MagicMock()
        event.is_set.side_effect = list(is_set_results) + [True] * 10
        event.wait.return_value = False
        return event

    def test_prints_table_with_prefix(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False])
        result = MagicMock(returncode=0, stdout=self.TABLE_V1, stderr='')
        with patch('rdeploy.tasks.subprocess.run', return_value=result):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert '[rollout] NAME' in out
        assert '[rollout] my-project-abc12   0/1' in out

    def test_unchanged_table_not_reprinted(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False, False])
        result = MagicMock(returncode=0, stdout=self.TABLE_V1, stderr='')
        with patch('rdeploy.tasks.subprocess.run', return_value=result):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert out.count('my-project') == 1

    def test_age_only_change_not_reprinted(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False, False])
        results = [MagicMock(returncode=0, stdout=self.TABLE_V1, stderr=''),
                   MagicMock(returncode=0, stdout=self.TABLE_V1_AGED, stderr='')]
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert out.count('my-project') == 1

    def test_restart_age_annotation_change_not_reprinted(self, capsys):
        from rdeploy.tasks import _watch_rollout
        # kubectl renders restarts as '2 (3m ago)'; only the '(3m ago)' part
        # ticking must not reprint the row.
        table_a = ('NAME               READY   STATUS    RESTARTS      AGE\n'
                   'my-project-abc12   1/1     Running   2 (3m ago)    5d\n')
        table_b = ('NAME               READY   STATUS    RESTARTS      AGE\n'
                   'my-project-abc12   1/1     Running   2 (4m ago)    5d\n')
        event = self._instant_event([False, False])
        results = [MagicMock(returncode=0, stdout=table_a, stderr=''),
                   MagicMock(returncode=0, stdout=table_b, stderr='')]
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert out.count('my-project') == 1

    def test_changed_row_reprinted_without_header(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False, False])
        results = [MagicMock(returncode=0, stdout=self.TABLE_V1, stderr=''),
                   MagicMock(returncode=0, stdout=self.TABLE_V2, stderr='')]
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert 'ContainerCreating' in out
        assert 'Running' in out
        # The header is a one-time baseline; changes print only the row.
        assert out.count('NAME') == 1

    def test_only_changed_rows_reprinted(self, capsys):
        from rdeploy.tasks import _watch_rollout
        table_v1 = ('NAME               READY   STATUS    RESTARTS   AGE\n'
                    'scheduler-abc12    1/1     Running   0          2y\n'
                    'worker-def34       1/1     Running   0          2y\n')
        table_v2 = ('NAME               READY   STATUS        RESTARTS   AGE\n'
                    'scheduler-abc12    1/1     Running       0          2y\n'
                    'worker-def34       1/1     Terminating   0          2y\n')
        event = self._instant_event([False, False])
        results = [MagicMock(returncode=0, stdout=table_v1, stderr=''),
                   MagicMock(returncode=0, stdout=table_v2, stderr='')]
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event)
        out = capsys.readouterr().out
        # scheduler pod never changed: baseline only. worker changed once.
        assert out.count('scheduler-abc12') == 1
        assert out.count('worker-def34') == 2
        assert 'Terminating' in out

    def test_pod_created_mid_upgrade_appears(self, capsys):
        from rdeploy.tasks import _watch_rollout
        table_v1 = ('NAME              READY   STATUS    RESTARTS   AGE\n'
                    'scheduler-abc12   1/1     Running   0          2y\n')
        table_v2 = ('NAME               READY   STATUS              RESTARTS   AGE\n'
                    'scheduler-abc12    1/1     Running             0          2y\n'
                    'scheduler-xyz99    0/1     ContainerCreating   0          2s\n')
        event = self._instant_event([False, False])
        results = [MagicMock(returncode=0, stdout=table_v1, stderr=''),
                   MagicMock(returncode=0, stdout=table_v2, stderr='')]
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert 'scheduler-xyz99' in out

    def test_gives_up_after_repeated_kubectl_failures(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False] * 10)
        result = MagicMock(returncode=1, stdout='',
                           stderr='error: current-context is not set\n')
        with patch('rdeploy.tasks.subprocess.run',
                   return_value=result) as mock_run:
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert 'progress display unavailable' in out
        assert 'current-context is not set' in out
        assert mock_run.call_count == 3

    def test_transient_failure_recovers(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False, False, False])
        results = [MagicMock(returncode=1, stdout='', stderr='boom\n'),
                   MagicMock(returncode=0, stdout=self.TABLE_V1, stderr=''),
                   MagicMock(returncode=1, stdout='', stderr='boom\n')]
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event)
        out = capsys.readouterr().out
        assert 'my-project' in out
        assert 'progress display unavailable' not in out

    def test_missing_kubectl_reports_unavailable(self, capsys):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False])
        with patch('rdeploy.tasks.subprocess.run',
                   side_effect=FileNotFoundError('kubectl')):
            _watch_rollout(event)  # must not raise
        out = capsys.readouterr().out
        assert 'progress display unavailable' in out

    def test_preset_stop_event_polls_nothing(self):
        import threading
        from rdeploy.tasks import _watch_rollout
        event = threading.Event()
        event.set()
        with patch('rdeploy.tasks.subprocess.run') as mock_run:
            _watch_rollout(event)
        assert not mock_run.called

    def test_display_mode_updates_region_with_full_table(self):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False, False])
        results = [MagicMock(returncode=0, stdout=self.TABLE_V1, stderr=''),
                   MagicMock(returncode=0, stdout=self.TABLE_V2, stderr='')]
        display = MagicMock()
        with patch('rdeploy.tasks.subprocess.run', side_effect=results):
            _watch_rollout(event, display=display)
        # Every poll redraws the whole table in place -- one update per poll.
        assert display.update.call_count == 2
        first_region = display.update.call_args_list[0][0][0]
        assert first_region[0].startswith('[rollout] NAME')
        assert any('ContainerCreating' in line for line in first_region)
        second_region = display.update.call_args_list[1][0][0]
        assert any('Running' in line for line in second_region)
        # Nothing is appended as scrolling output in display mode.
        assert not display.log.called

    def test_display_mode_failure_clears_region_and_logs(self):
        from rdeploy.tasks import _watch_rollout
        event = self._instant_event([False] * 10)
        result = MagicMock(returncode=1, stdout='', stderr='boom\n')
        display = MagicMock()
        with patch('rdeploy.tasks.subprocess.run', return_value=result):
            _watch_rollout(event, display=display)
        display.update.assert_called_with([])
        logged = display.log.call_args[0][0]
        assert 'progress display unavailable' in logged
        assert 'boom' in logged


class TestRolloutDisplay:
    def _stream(self):
        import io

        class Buf(io.StringIO):
            pass

        return Buf()

    def test_first_update_draws_without_cursor_movement(self):
        from rdeploy.tasks import _RolloutDisplay
        stream = self._stream()
        display = _RolloutDisplay(stream)
        display.update(['line-one', 'line-two'])
        out = stream.getvalue()
        assert '\x1b[' + '2A' not in out  # nothing to move over yet
        assert 'line-one\x1b[K\n' in out
        assert 'line-two\x1b[K\n' in out

    def test_second_update_moves_up_over_previous_region(self):
        from rdeploy.tasks import _RolloutDisplay
        stream = self._stream()
        display = _RolloutDisplay(stream)
        display.update(['line-one', 'line-two'])
        stream.truncate(0)
        stream.seek(0)
        display.update(['line-three'])
        out = stream.getvalue()
        assert out.startswith('\x1b[2A')  # cursor up over the 2 old lines
        assert 'line-three\x1b[K\n' in out
        assert out.endswith('\x1b[J')  # old extra line cleared

    def test_log_scrolls_above_region(self):
        from rdeploy.tasks import _RolloutDisplay
        stream = self._stream()
        display = _RolloutDisplay(stream)
        display.update(['region-line'])
        stream.truncate(0)
        stream.seek(0)
        display.log('helm says hi\n')
        out = stream.getvalue()
        # Moves up over the region, writes the log line, redraws the region.
        assert out.startswith('\x1b[1A')
        assert out.index('helm says hi') < out.index('region-line')

    def test_region_lines_truncated_to_terminal_width(self):
        import os
        from rdeploy.tasks import _RolloutDisplay
        stream = self._stream()
        display = _RolloutDisplay(stream)
        with patch('rdeploy.tasks.shutil.get_terminal_size',
                   return_value=os.terminal_size((20, 24))):
            display.update(['x' * 100])
        out = stream.getvalue()
        assert 'x' * 19 + '\x1b[K' in out
        assert 'x' * 20 not in out


class TestLogStream:
    def test_buffers_partial_lines(self):
        from rdeploy.tasks import _LogStream
        display = MagicMock()
        stream = _LogStream(display)
        stream.write('partial')
        assert not display.log.called
        stream.write(' line\nnext-')
        display.log.assert_called_once_with('partial line\n')
        stream.drain()
        assert display.log.call_args[0][0] == 'next-\n'

    def test_multiple_complete_lines_forwarded_together(self):
        from rdeploy.tasks import _LogStream
        display = MagicMock()
        stream = _LogStream(display)
        stream.write('one\ntwo\n')
        display.log.assert_called_once_with('one\ntwo\n')

    def test_drain_without_remainder_is_noop(self):
        from rdeploy.tasks import _LogStream
        display = MagicMock()
        stream = _LogStream(display)
        stream.write('done\n')
        display.log.reset_mock()
        stream.drain()
        assert not display.log.called


class TestGitRelease:
    def test_creates_and_pushes_tag(self, mock_ctx):
        with patch('rdeploy.tasks.confirm'):
            with patch('rdeploy.tasks.next_version', return_value='1.3.0'):
                git_release(mock_ctx, version_bump='minor')
        assert mock_ctx.run.call_count == 2
        tag_call = mock_ctx.run.call_args_list[0][0][0]
        push_call = mock_ctx.run.call_args_list[1][0][0]
        assert "git tag 'v1.3.0'" in tag_call
        assert "git push origin v1.3.0" in push_call

    def test_force_skips_confirm(self, mock_ctx):
        with patch('rdeploy.tasks.next_version', return_value='2.0.0'):
            git_release(mock_ctx, version_bump='major', force=True)
        assert mock_ctx.run.call_count == 2

    def test_pre_release_exits(self, mock_ctx):
        with patch('rdeploy.tasks.confirm'):
            with pytest.raises(SystemExit):
                git_release(mock_ctx, version_bump='pre')



class TestInteractiveCommands:
    # shell and manage hand the terminal straight to kubectl instead of going
    # through invoke's pty layer, which cannot forward stdin on Python 3.14.

    def _run(self, task, sample_settings_v3, *args, returncode=0):
        settings = yaml.safe_load(open(sample_settings_v3))
        with patch('rdeploy.tasks.get_settings', return_value=settings), \
                patch('rdeploy.tasks.set_context'), \
                patch('rdeploy.tasks.build_management_cmd',
                      return_value='kubectl run management') as build, \
                patch('rdeploy.tasks.subprocess.run',
                      return_value=MagicMock(returncode=returncode)) as run:
            task(*args)
        return build, run

    def test_shell_runs_kubectl_on_the_terminal(self, mock_ctx, sample_settings_v3):
        build, run = self._run(shell, sample_settings_v3, mock_ctx, 'staging')
        assert build.call_args[0][1] == '/bin/bash'
        run.assert_called_once_with('kubectl run management', shell=True)
        mock_ctx.run.assert_not_called()

    def test_manage_runs_the_management_command(self, mock_ctx, sample_settings_v3):
        build, run = self._run(
            manage, sample_settings_v3, mock_ctx, 'staging', 'migrate')
        assert build.call_args[0][1] == 'python manage.py migrate'
        run.assert_called_once_with('kubectl run management', shell=True)
        mock_ctx.run.assert_not_called()

    def test_exit_code_is_propagated(self, mock_ctx, sample_settings_v3):
        with pytest.raises(SystemExit) as exc:
            self._run(
                shell, sample_settings_v3, mock_ctx, 'staging', returncode=3)
        assert exc.value.code == 3


class TestUploadStatic:
    def _rsync_call(self, mock_ctx):
        from rdeploy.tasks import upload_static
        with patch('rdeploy.tasks.set_project'):
            upload_static(mock_ctx, 'production', 'my-static-bucket')
        rsync = [c for c in mock_ctx.run.call_args_list
                 if 'gcloud storage rsync' in c.args[0]]
        assert len(rsync) == 1
        return rsync[0]

    def test_rsync_uses_one_process_many_threads(self, mock_ctx, monkeypatch):
        monkeypatch.delenv('CLOUDSDK_STORAGE_PROCESS_COUNT', raising=False)
        monkeypatch.delenv('CLOUDSDK_STORAGE_THREAD_COUNT', raising=False)
        call = self._rsync_call(mock_ctx)
        assert '--delete-unmatched-destination-objects' in call.args[0]
        assert 'gs://my-static-bucket' in call.args[0]
        assert call.kwargs['env'] == {
            'CLOUDSDK_STORAGE_PROCESS_COUNT': '1',
            'CLOUDSDK_STORAGE_THREAD_COUNT': '16',
        }

    def test_rsync_keeps_env_overrides(self, mock_ctx, monkeypatch):
        monkeypatch.setenv('CLOUDSDK_STORAGE_PROCESS_COUNT', '4')
        monkeypatch.setenv('CLOUDSDK_STORAGE_THREAD_COUNT', '8')
        call = self._rsync_call(mock_ctx)
        assert call.kwargs['env'] == {
            'CLOUDSDK_STORAGE_PROCESS_COUNT': '4',
            'CLOUDSDK_STORAGE_THREAD_COUNT': '8',
        }


# Secret Manager (`rdeploy secret ...`)
#######################################
import base64
import io
import subprocess

from rdeploy import secret_manager as sm
from rdeploy.main import secret_argv


@pytest.fixture
def secret_service(tmp_path, monkeypatch):
    """A service checkout with rdeploy.yaml and a values file turning on
    secretManager, as the cwd."""
    values = tmp_path / "etc" / "helm" / "staging"
    values.mkdir(parents=True)
    (values / "values.yaml").write_text(yaml.dump({
        "secretManager": {
            "enabled": True,
            "environment": "staging",
            "keys": ["DJANGO_SECRET", "POSTGRES_PASSWORD"],
        },
    }))
    settings = {
        "version": "3",
        "configs": {
            "staging": {
                "namespace": "my-service-staging",
                "project_name": "my-service",
                "kube_context": "gke_my-project_us-central1_cluster-1",
                "helm_values_path": "./etc/helm/staging/values.yaml",
                "cloud_provider": {"name": "gcp", "project": "my-project",
                                   "region": "us-central1"},
            }
        },
    }
    (tmp_path / "rdeploy.yaml").write_text(yaml.dump(settings))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER", raising=False)
    monkeypatch.setenv("GOOGLE_API_USE_CLIENT_CERTIFICATE", "true")
    return tmp_path


def _done(returncode=0, stdout=b'', stderr=b''):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class FakeSecretManager:
    """Stands in for subprocess.run: answers `gcloud secrets ...` from an
    in-memory store and records every call."""

    def __init__(self, versions=None):
        # {secret name: [(version, state)]}
        self.versions = versions or {}
        self.added = {}
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if cmd[:2] == ['gcloud', 'config']:
            return subprocess.CompletedProcess(cmd, 0, 'false\n', '')
        assert cmd[:2] == ['gcloud', 'secrets'], cmd
        args = cmd[2:]
        if args[:2] == ['versions', 'list']:
            name = args[2]
            if name not in self.versions:
                return _done(1, stderr=b'ERROR: NOT_FOUND: Secret not found')
            found = [{'name': 'projects/1/locations/us-central1/secrets/{0}/versions/{1}'
                              .format(name, v), 'state': state,
                      'createTime': '2026-11-25T11:57:54.914113Z'}
                     for v, state in reversed(self.versions[name])]
            return _done(stdout=json.dumps(found[:1]).encode())
        if args[:2] == ['versions', 'add']:
            name = args[2]
            if name not in self.versions:
                return _done(1, stderr=b'ERROR: NOT_FOUND: Secret not found')
            self.versions[name].append((len(self.versions[name]) + 1, 'ENABLED'))
            self.added.setdefault(name, []).append(kwargs['input'])
            return _done()
        if args[0] == 'create':
            self.versions[args[1]] = []
            return _done()
        if args[0] == 'list':
            return _done(stdout='\n'.join(self.versions).encode())
        raise AssertionError(cmd)

    def gcloud_calls(self):
        return [c for c, _ in self.calls if c[:2] == ['gcloud', 'secrets']]


class TestSecretSettings:
    def test_names_follow_the_chart(self, secret_service):
        _, _, smset = sm.load_settings('staging')
        assert smset.name_of('DJANGO_SECRET') == 'staging--my-service--DJANGO_SECRET'
        assert (smset.project, smset.location) == ('my-project', 'us-central1')
        assert smset.labels() == {'env': 'staging', 'service': 'my-service',
                                  'managed-by': 'rdeploy'}

    def test_missing_location_exits(self, secret_service):
        settings = yaml.safe_load(open('rdeploy.yaml'))
        provider = settings['configs']['staging']['cloud_provider']
        del provider['region']
        provider['zone'] = 'us-central1-a'
        (secret_service / 'rdeploy.yaml').write_text(yaml.dump(settings))
        with pytest.raises(SystemExit, match='secretManager.location'):
            sm.load_settings('staging')

    def test_values_override_service_project_and_location(self):
        smset = sm.SecretSettings('staging', {'project_name': 'release'}, {
            'secretManager': {'environment': 'staging', 'service': 'other',
                              'project': 'p', 'location': 'us-east1', 'keys': ['A']}})
        assert smset.name_of('A') == 'staging--other--A'
        assert (smset.project, smset.location) == ('p', 'us-east1')

    def test_prefix_override(self):
        smset = sm.SecretSettings('staging', {'project_name': 'release'}, {
            'secretManager': {'prefix': 'custom-', 'keys': ['A']}})
        assert smset.name_of('A') == 'custom-A'

    def test_missing_environment_exits(self, secret_service):
        path = secret_service / 'etc/helm/staging/values.yaml'
        path.write_text(yaml.dump({'secretManager': {'keys': ['A']}}))
        with pytest.raises(SystemExit, match='secretManager.environment'):
            sm.load_settings('staging')

    def test_missing_keys_exits(self, secret_service):
        path = secret_service / 'etc/helm/staging/values.yaml'
        path.write_text(yaml.dump({'secretManager': {'environment': 'staging'}}))
        with pytest.raises(SystemExit, match='No secretManager.keys'):
            sm.load_settings('staging')


class TestGcloudEndpoint:
    def test_mtls_endpoint_with_client_certificate_env(self, monkeypatch):
        monkeypatch.delenv('CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER', raising=False)
        monkeypatch.setenv('GOOGLE_API_USE_CLIENT_CERTIFICATE', 'true')
        with patch('rdeploy.secret_manager.subprocess.run') as run:
            env = sm.gcloud_env('us-central1')
        run.assert_not_called()
        assert env['CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER'] == \
            'https://secretmanager.us-central1.rep.mtls.googleapis.com/'

    def test_mtls_endpoint_with_gcloud_config(self, monkeypatch):
        monkeypatch.delenv('CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER', raising=False)
        monkeypatch.delenv('GOOGLE_API_USE_CLIENT_CERTIFICATE', raising=False)
        with patch('rdeploy.secret_manager.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 0, 'True\n', '')):
            env = sm.gcloud_env('us-central1')
        assert '.rep.mtls.' in env['CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER']

    def test_regional_endpoint_without_client_certificate(self, monkeypatch):
        monkeypatch.delenv('CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER', raising=False)
        monkeypatch.delenv('GOOGLE_API_USE_CLIENT_CERTIFICATE', raising=False)
        with patch('rdeploy.secret_manager.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 1, '', '')):
            env = sm.gcloud_env('us-central1')
        assert env['CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER'] == \
            'https://secretmanager.us-central1.rep.googleapis.com/'

    def test_existing_override_wins(self, monkeypatch):
        monkeypatch.setenv('CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER', 'https://x/')
        assert sm.gcloud_env('us-central1')[
            'CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER'] == 'https://x/'


class TestSecretCheck:
    def test_ok_when_every_key_enabled(self, mock_ctx, secret_service, capsys):
        fake = FakeSecretManager({
            'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')],
            'staging--my-service--POSTGRES_PASSWORD': [(1, 'DISABLED'), (2, 'ENABLED')],
        })
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            sm.check(mock_ctx, 'staging')
        out = capsys.readouterr().out
        assert 'ok       staging--my-service--DJANGO_SECRET (version 1)' in out
        assert 'ok       staging--my-service--POSTGRES_PASSWORD (version 2)' in out
        # Every gcloud call names the regional secrets and the mTLS endpoint.
        for cmd, kwargs in fake.calls:
            if cmd[:2] == ['gcloud', 'secrets']:
                assert '--project=my-project' in cmd
                assert '--location=us-central1' in cmd
                assert kwargs['env']['CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER'] == \
                    'https://secretmanager.us-central1.rep.mtls.googleapis.com/'

    def test_missing_secret_exits_nonzero(self, mock_ctx, secret_service, capsys):
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')]})
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            with pytest.raises(SystemExit):
                sm.check(mock_ctx, 'staging')
        assert 'MISSING  staging--my-service--POSTGRES_PASSWORD' in capsys.readouterr().out

    def test_disabled_latest_version_fails(self, mock_ctx, secret_service, capsys):
        fake = FakeSecretManager({
            'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED'), (2, 'DISABLED')],
            'staging--my-service--POSTGRES_PASSWORD': [(1, 'ENABLED')],
        })
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            with pytest.raises(SystemExit):
                sm.check(mock_ctx, 'staging')
        assert 'DISABLED staging--my-service--DJANGO_SECRET (version 2)' in capsys.readouterr().out

    def test_secret_with_no_versions_is_missing(self, mock_ctx, secret_service, capsys):
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': [],
                                  'staging--my-service--POSTGRES_PASSWORD': [(1, 'ENABLED')]})
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            with pytest.raises(SystemExit):
                sm.check(mock_ctx, 'staging')
        assert 'MISSING  staging--my-service--DJANGO_SECRET' in capsys.readouterr().out

    def test_permission_error_fails(self, mock_ctx, secret_service, capsys):
        def run(cmd, **kwargs):
            return _done(1, stderr=b'ERROR: PERMISSION_DENIED: denied')
        with patch('rdeploy.secret_manager.subprocess.run', run):
            with pytest.raises(SystemExit):
                sm.check(mock_ctx, 'staging')
        assert 'PERMISSION_DENIED' in capsys.readouterr().out


class TestSecretList:
    def test_lists_keys_and_extra_secrets_without_values(self, mock_ctx, secret_service, capsys):
        fake = FakeSecretManager({
            'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')],
            'staging--my-service--OLD_KEY': [(3, 'ENABLED')],
        })
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            sm.list_secrets(mock_ctx, 'staging')
        out = capsys.readouterr().out.splitlines()
        assert out[0].split() == ['staging--my-service--DJANGO_SECRET', 'version', '1',
                                  'ENABLED', '2026-11-25', '11:57', 'UTC']
        assert 'not in secretManager.keys' in out[1]
        assert out[2].split() == ['staging--my-service--POSTGRES_PASSWORD', 'missing']
        assert not any('access' in c for c in fake.gcloud_calls())


class TestSecretSet:
    def test_value_from_stdin_goes_to_gcloud_stdin_only(self, mock_ctx, secret_service,
                                                        monkeypatch, capsys):
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')]})
        monkeypatch.setattr('sys.stdin', io.StringIO('s3cr3t-value\n'))
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            sm.set_secret(mock_ctx, 'staging', 'DJANGO_SECRET')
        assert fake.added == {'staging--my-service--DJANGO_SECRET': [b's3cr3t-value']}
        assert not any('s3cr3t' in ' '.join(c) for c in fake.gcloud_calls())
        out = capsys.readouterr()
        assert 's3cr3t' not in out.out + out.err
        assert 'set     staging--my-service--DJANGO_SECRET' in out.out
        assert '--data-file=-' in fake.gcloud_calls()[0]

    def test_creates_missing_secret_with_labels(self, mock_ctx, secret_service,
                                                monkeypatch, capsys):
        fake = FakeSecretManager()
        monkeypatch.setattr('sys.stdin', io.StringIO('value'))
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            sm.set_secret(mock_ctx, 'staging', 'POSTGRES_PASSWORD')
        create = [c for c in fake.gcloud_calls() if c[2] == 'create'][0]
        assert create[3] == 'staging--my-service--POSTGRES_PASSWORD'
        assert '--labels=env=staging,service=my-service,managed-by=rdeploy' in create
        assert fake.added == {'staging--my-service--POSTGRES_PASSWORD': [b'value']}
        assert 'created staging--my-service--POSTGRES_PASSWORD' in capsys.readouterr().out

    def test_hidden_prompt_on_a_terminal(self, mock_ctx, secret_service, monkeypatch):
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': []})
        stdin = MagicMock()
        stdin.isatty.return_value = True
        monkeypatch.setattr('sys.stdin', stdin)
        with patch('rdeploy.secret_manager.getpass.getpass', side_effect=['abc', 'abc']):
            with patch('rdeploy.secret_manager.subprocess.run', fake):
                sm.set_secret(mock_ctx, 'staging', 'DJANGO_SECRET')
        assert fake.added == {'staging--my-service--DJANGO_SECRET': [b'abc']}

    def test_mismatched_prompt_exits(self, mock_ctx, secret_service, monkeypatch):
        stdin = MagicMock()
        stdin.isatty.return_value = True
        monkeypatch.setattr('sys.stdin', stdin)
        with patch('rdeploy.secret_manager.getpass.getpass', side_effect=['abc', 'abd']):
            with patch('rdeploy.secret_manager.subprocess.run') as run:
                with pytest.raises(SystemExit, match="don't match"):
                    sm.set_secret(mock_ctx, 'staging', 'DJANGO_SECRET')
        assert not any(c.args[0][:2] == ['gcloud', 'secrets'] for c in run.call_args_list)

    def test_empty_stdin_exits(self, mock_ctx, secret_service, monkeypatch):
        monkeypatch.setattr('sys.stdin', io.StringIO('\n'))
        with patch('rdeploy.secret_manager.subprocess.run', FakeSecretManager()):
            with pytest.raises(SystemExit, match='Empty value'):
                sm.set_secret(mock_ctx, 'staging', 'DJANGO_SECRET')

    def test_generate(self, mock_ctx, secret_service, capsys):
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': []})
        with patch('rdeploy.secret_manager.subprocess.run', fake):
            sm.set_secret(mock_ctx, 'staging', 'DJANGO_SECRET', generate=True)
        value = fake.added['staging--my-service--DJANGO_SECRET'][0]
        assert len(value) == 64
        assert value.decode() not in capsys.readouterr().out

    def test_invalid_key_exits(self, mock_ctx, secret_service):
        with pytest.raises(SystemExit, match='not a valid'):
            sm.set_secret(mock_ctx, 'staging', 'BAD-KEY')

    def test_key_not_in_values_warns(self, mock_ctx, secret_service, monkeypatch, capsys):
        monkeypatch.setattr('sys.stdin', io.StringIO('v'))
        with patch('rdeploy.secret_manager.subprocess.run', FakeSecretManager()):
            sm.set_secret(mock_ctx, 'staging', 'OTHER')
        assert "OTHER isn't in secretManager.keys" in capsys.readouterr().err


class TestSecretRestart:
    def test_restarts_the_release_deployments(self, mock_ctx, secret_service):
        mock_ctx.run.side_effect = [
            MagicMock(failed=False, stdout='deployment.apps/my-service\ndeployment.apps/worker\n'),
            MagicMock(failed=False), MagicMock(failed=False), MagicMock(failed=False)]
        sm.restart(mock_ctx, 'staging')
        cmds = [c.args[0] for c in mock_ctx.run.call_args_list]
        target = ('--context gke_my-project_us-central1_cluster-1'
                  ' --namespace my-service-staging')
        assert cmds[0] == ('kubectl {0} get deployments'
                           ' -l app.kubernetes.io/instance=my-service -o name'.format(target))
        assert cmds[1] == ('kubectl {0} rollout restart'
                           ' deployment.apps/my-service deployment.apps/worker'.format(target))
        assert cmds[2].endswith('rollout status deployment.apps/my-service --timeout=5m')
        assert cmds[3].endswith('rollout status deployment.apps/worker --timeout=5m')

    def test_kubectl_failure_exits(self, mock_ctx, secret_service):
        mock_ctx.run.return_value = MagicMock(failed=True, stdout='')
        with pytest.raises(SystemExit, match='kubectl-login'):
            sm.restart(mock_ctx, 'staging')


class TestSecretMigrate:
    def _k8s(self, secrets, list_fails=False):
        """subprocess.run for kubectl answering from {secret: {field: value}},
        falling through to a FakeSecretManager for gcloud."""
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')],
                                  'staging--my-service--POSTGRES_PASSWORD': []})

        def run(cmd, **kwargs):
            if cmd[0] != 'kubectl':
                return fake(cmd, **kwargs)
            fake.calls.append((cmd, kwargs))
            assert cmd[1:5] == ['--context', 'gke_my-project_us-central1_cluster-1',
                                '--namespace', 'my-service-staging']
            args = cmd[5:]
            if args == ['get', 'secrets', '-o', 'name']:
                if list_fails:
                    return subprocess.CompletedProcess(cmd, 1, '', 'error: Unauthorized')
                return subprocess.CompletedProcess(
                    cmd, 0, ''.join('secret/{0}\n'.format(s) for s in secrets), '')
            if args[:2] == ['get', 'secret']:
                data = {k: base64.b64encode(v.encode()).decode()
                        for k, v in secrets[args[2]].items()}
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({'data': data}), '')
            raise AssertionError(cmd)
        return fake, run

    def test_copies_values_through_stdin(self, mock_ctx, secret_service, capsys):
        fake, run = self._k8s({'my-service': {'DJANGO_SECRET': 'django-value'},
                               'postgres': {'postgres-password': 'pg-value'}})
        with patch('rdeploy.secret_manager.subprocess.run', run):
            sm.migrate(mock_ctx, 'staging',
                       map=['POSTGRES_PASSWORD=postgres/postgres-password'])
        assert fake.added == {
            'staging--my-service--DJANGO_SECRET': [b'django-value'],
            'staging--my-service--POSTGRES_PASSWORD': [b'pg-value'],
        }
        out = capsys.readouterr().out
        assert 'value' not in out.replace('values', '')
        assert 'copy    my-service/DJANGO_SECRET -> staging--my-service--DJANGO_SECRET' in out
        assert 'ok       staging--my-service--POSTGRES_PASSWORD (version 1)' in out
        for cmd, _ in fake.calls:
            assert 'django-value' not in ' '.join(cmd)
            assert 'pg-value' not in ' '.join(cmd)

    def test_dry_run_adds_nothing(self, mock_ctx, secret_service, capsys):
        fake, run = self._k8s({'my-service': {'DJANGO_SECRET': 'x', 'POSTGRES_PASSWORD': 'y'}})
        with patch('rdeploy.secret_manager.subprocess.run', run):
            sm.migrate(mock_ctx, 'staging', dry_run=True)
        assert fake.added == {}
        assert not fake.gcloud_calls()
        assert capsys.readouterr().out.count('copy    ') == 2

    def test_skips_missing_secret_and_field(self, mock_ctx, secret_service, capsys):
        fake, run = self._k8s({'my-service': {'DJANGO_SECRET': 'x'}})
        with patch('rdeploy.secret_manager.subprocess.run', run):
            with pytest.raises(SystemExit):  # check fails: POSTGRES_PASSWORD has no version
                sm.migrate(mock_ctx, 'staging',
                           map=['POSTGRES_PASSWORD=postgres/postgres-password'])
        out = capsys.readouterr().out
        assert 'skip    POSTGRES_PASSWORD (no Secret postgres in my-service-staging)' in out
        assert fake.added == {'staging--my-service--DJANGO_SECRET': [b'x']}

    def test_fails_early_when_kubectl_cannot_read(self, mock_ctx, secret_service):
        fake, run = self._k8s({}, list_fails=True)
        with patch('rdeploy.secret_manager.subprocess.run', run):
            with pytest.raises(SystemExit, match='rdeploy kubectl-login'):
                sm.migrate(mock_ctx, 'staging')
        assert not fake.gcloud_calls()

    def test_bad_map_exits(self, mock_ctx, secret_service):
        with pytest.raises(SystemExit, match='KEY=secret/field'):
            sm.migrate(mock_ctx, 'staging', map=['POSTGRES_PASSWORD=postgres'])


class TestUpgradeSecretCheck:
    def test_upgrade_checks_secrets_before_helm(self, mock_ctx, secret_service):
        settings = yaml.safe_load(open('rdeploy.yaml'))
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')]})
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.secret_manager.subprocess.run', fake):
                    with pytest.raises(SystemExit, match='rdeploy secret set staging'):
                        upgrade(mock_ctx, 'staging', tag='1.2.3')
        mock_ctx.run.assert_not_called()

    def test_upgrade_runs_helm_when_secrets_ok(self, mock_ctx, secret_service):
        settings = yaml.safe_load(open('rdeploy.yaml'))
        settings['configs']['staging'].update(helm_chart='rehive/service',
                                              helm_chart_version='1.4.0')
        mock_ctx.run.return_value = MagicMock(failed=False)
        fake = FakeSecretManager({'staging--my-service--DJANGO_SECRET': [(1, 'ENABLED')],
                                  'staging--my-service--POSTGRES_PASSWORD': [(1, 'ENABLED')]})
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.secret_manager.subprocess.run', fake):
                    with patch('rdeploy.tasks._watch_rollout'):
                        upgrade(mock_ctx, 'staging', tag='1.2.3')
        assert 'helm upgrade my-service' in mock_ctx.run.call_args[0][0]

    def test_no_secret_check_skips_it(self, mock_ctx, secret_service):
        settings = yaml.safe_load(open('rdeploy.yaml'))
        settings['configs']['staging'].update(helm_chart='rehive/service',
                                              helm_chart_version='1.4.0')
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.secret_manager.subprocess.run') as run:
                    with patch('rdeploy.tasks._watch_rollout'):
                        upgrade(mock_ctx, 'staging', tag='1.2.3', secret_check=False)
        run.assert_not_called()

    def test_not_checked_when_secret_manager_off(self, mock_ctx, secret_service):
        (secret_service / 'etc/helm/staging/values.yaml').write_text(
            yaml.dump({'secretManager': {'enabled': False, 'keys': ['A']}}))
        settings = yaml.safe_load(open('rdeploy.yaml'))
        settings['configs']['staging'].update(helm_chart='rehive/service',
                                              helm_chart_version='1.4.0')
        mock_ctx.run.return_value = MagicMock(failed=False)
        with patch('rdeploy.tasks.get_settings', return_value=settings):
            with patch('rdeploy.tasks.set_context'):
                with patch('rdeploy.secret_manager.subprocess.run') as run:
                    with patch('rdeploy.tasks._watch_rollout'):
                        upgrade(mock_ctx, 'staging', tag='1.2.3')
        run.assert_not_called()


class TestSecretCommandLine:
    @pytest.mark.parametrize('argv, expected', [
        (['rdeploy', 'secret', 'set', 'staging', 'KEY'],
         ['rdeploy', 'secret.set', 'staging', 'KEY']),
        (['rdeploy', 'secret', 'list', 'production'],
         ['rdeploy', 'secret.list', 'production']),
        (['rdeploy', 'secret.check', 'staging'], ['rdeploy', 'secret.check', 'staging']),
        (['rdeploy', 'decode-secret', 'staging', 'secret'],
         ['rdeploy', 'decode-secret', 'staging', 'secret']),
        (['rdeploy', 'upgrade', 'staging', '1.0'], ['rdeploy', 'upgrade', 'staging', '1.0']),
        # Only the command word counts: `secret list` later on is an argument.
        (['rdeploy', 'manage', 'staging', 'secret', 'list'],
         ['rdeploy', 'manage', 'staging', 'secret', 'list']),
        (['rdeploy', 'upgrade', 'secret', 'set'], ['rdeploy', 'upgrade', 'secret', 'set']),
        # Core flags before the command are skipped.
        (['rdeploy', '--echo', 'secret', 'check', 'staging'],
         ['rdeploy', '--echo', 'secret.check', 'staging']),
    ])
    def test_secret_argv(self, argv, expected):
        assert secret_argv(argv) == expected

    def test_secret_tasks_are_registered(self):
        from rdeploy.main import program
        names = program.namespace.task_names
        for action in sm.ACTIONS:
            assert 'secret.' + action in names

    def test_deprecated_kubernetes_secret_tasks(self):
        from rdeploy.tasks import decode_secret
        assert upload_secrets.__doc__.strip().startswith('Deprecated')
        assert decode_secret.__doc__.strip().startswith('Deprecated')
