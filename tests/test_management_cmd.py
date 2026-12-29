import json
import shlex
from unittest.mock import patch, MagicMock

import pytest
from invoke.exceptions import ParseError
from kubernetes.client.models import (
    V1ConfigMapVolumeSource, V1Container, V1CSIVolumeSource, V1Deployment,
    V1DeploymentSpec, V1EnvVar, V1LabelSelector, V1LocalObjectReference, V1ObjectMeta,
    V1Affinity, V1NodeAffinity, V1NodeSelector, V1NodeSelectorRequirement,
    V1NodeSelectorTerm, V1PodSecurityContext, V1PodSpec, V1PodTemplateSpec,
    V1SecurityContext, V1SecretVolumeSource, V1Toleration,
    V1Volume, V1VolumeMount,
)

from kubernetes.config.config_exception import ConfigException

from rdeploy.utils import build_management_cmd, management_pod_overrides, retag_image

LOADER = '/opt/rehive/bin/with-secrets'
IMAGE = 'registry.example.com/example-service:1.2.3'


def plain_deployment(pull_secret=True):
    container = V1Container(
        name='example-service', image=IMAGE,
        command=['gunicorn', 'config.wsgi'],
        env=[V1EnvVar(name='DJANGO_SETTINGS_MODULE', value='config.settings')],
        volume_mounts=[V1VolumeMount(name='credentials', mount_path='/etc/credentials')],
        security_context=V1SecurityContext(run_as_user=1000),
    )
    return V1Deployment(
        metadata=V1ObjectMeta(name='example-service'),
        spec=V1DeploymentSpec(
            selector=V1LabelSelector(match_labels={"app": "example-service"}),
            template=V1PodTemplateSpec(spec=V1PodSpec(
                containers=[container],
                image_pull_secrets=[V1LocalObjectReference(name='regcred')] if pull_secret else None,
                service_account_name='example-service',
                volumes=[V1Volume(name='credentials',
                                  secret=V1SecretVolumeSource(secret_name='credentials'))],
            )),
        ),
    )


def secret_manager_deployment():
    """The shape the rehive-service chart renders with secretManager.enabled."""
    container = V1Container(
        name='example-service', image=IMAGE,
        command=[LOADER, 'gunicorn', 'config.wsgi'],
        env=[V1EnvVar(name='DJANGO_SETTINGS_MODULE', value='config.settings')],
        volume_mounts=[
            V1VolumeMount(name='secret-manager', mount_path='/var/run/secrets/rehive', read_only=True),
            V1VolumeMount(name='with-secrets', mount_path='/opt/rehive/bin', read_only=True),
        ],
        security_context=V1SecurityContext(run_as_non_root=True),
    )
    return V1Deployment(
        metadata=V1ObjectMeta(name='example-service', annotations={
            'rehive.com/entrypoint': LOADER,
            'rehive.com/min-rdeploy': '0.5.0',
        }),
        spec=V1DeploymentSpec(
            selector=V1LabelSelector(match_labels={"app": "example-service"}),
            template=V1PodTemplateSpec(spec=V1PodSpec(
                containers=[container],
                service_account_name='example-service',
                node_selector={'iam.gke.io/gke-metadata-server-enabled': 'true'},
                tolerations=[V1Toleration(key='dedicated', operator='Equal',
                                          value='apps', effect='NoSchedule')],
                affinity=V1Affinity(node_affinity=V1NodeAffinity(
                    required_during_scheduling_ignored_during_execution=V1NodeSelector(
                        node_selector_terms=[V1NodeSelectorTerm(match_expressions=[
                            V1NodeSelectorRequirement(key='pool', operator='In', values=['apps'])])]))),
                security_context=V1PodSecurityContext(fs_group=1000),
                volumes=[
                    V1Volume(name='secret-manager', csi=V1CSIVolumeSource(
                        driver='secrets-store-gke.csi.k8s.io', read_only=True,
                        volume_attributes={'secretProviderClass': 'example-service-secret-manager'})),
                    V1Volume(name='with-secrets', config_map=V1ConfigMapVolumeSource(
                        name='example-service-with-secrets', default_mode=0o555)),
                    V1Volume(name='unused', config_map=V1ConfigMapVolumeSource(name='unused')),
                ],
            )),
        ),
    )


class TestManagementArguments:
    @pytest.mark.parametrize('factory, prefix', [
        (plain_deployment, []),
        (secret_manager_deployment, [LOADER]),
    ])
    def test_quoted_arguments(self, factory, prefix):
        cmd = """python manage.py shell -c 'print(1 + 1)' --label "two words" ''"""
        overrides = management_pod_overrides(factory(), cmd)
        assert overrides['spec']['containers'][0]['command'] == prefix + [
            'python', 'manage.py', 'shell', '-c', 'print(1 + 1)', '--label', 'two words', '']

    def test_unmatched_quote(self):
        with pytest.raises(ParseError, match='Invalid management command'):
            management_pod_overrides(plain_deployment(), "python manage.py loaddata 'file")


class TestPlainDeployment:
    def test_overrides_are_unchanged(self):
        overrides = management_pod_overrides(
            plain_deployment(), 'python manage.py migrate')
        assert overrides == {'spec': {
            'containers': [{
                'args': [],
                'command': ['python', 'manage.py', 'migrate'],
                'env': [{'name': 'DJANGO_SETTINGS_MODULE', 'value': 'config.settings'}],
                'image': IMAGE,
                'name': 'management',
                'stdin': True,
                'tty': True,
            }],
            'imagePullSecrets': [{'name': 'regcred'}],
        }}

    def test_no_pull_secret(self):
        overrides = management_pod_overrides(plain_deployment(pull_secret=False), '/bin/bash')
        assert 'imagePullSecrets' not in overrides['spec']
        assert overrides['spec']['containers'][0]['command'] == ['/bin/bash']

    def test_tag_swaps_the_image_tag(self):
        overrides = management_pod_overrides(plain_deployment(), '/bin/bash', 'abc123')
        assert overrides['spec']['containers'][0]['image'] == \
            'registry.example.com/example-service:abc123'


class TestSecretManagerDeployment:
    def test_command_is_wrapped_in_the_loader(self):
        overrides = management_pod_overrides(
            secret_manager_deployment(), 'python manage.py showmigrations')
        assert overrides['spec']['containers'][0]['command'] == \
            [LOADER, 'python', 'manage.py', 'showmigrations']

    def test_shell_is_wrapped_in_the_loader(self):
        overrides = management_pod_overrides(secret_manager_deployment(), '/bin/bash')
        assert overrides['spec']['containers'][0]['command'] == [LOADER, '/bin/bash']

    def test_pod_gets_what_the_loader_needs(self):
        spec = management_pod_overrides(secret_manager_deployment(), 'python manage.py check')['spec']
        container = spec['containers'][0]
        assert [m['name'] for m in container['volumeMounts']] == ['secret-manager', 'with-secrets']
        assert container['volumeMounts'][0]['mountPath'] == '/var/run/secrets/rehive'
        assert spec['volumes'] == [
            {'name': 'secret-manager', 'csi': {
                'driver': 'secrets-store-gke.csi.k8s.io', 'readOnly': True,
                'volumeAttributes': {'secretProviderClass': 'example-service-secret-manager'}}},
            {'name': 'with-secrets', 'configMap': {
                'name': 'example-service-with-secrets', 'defaultMode': 0o555}},
        ]
        assert spec['serviceAccountName'] == 'example-service'
        assert spec['nodeSelector'] == {'iam.gke.io/gke-metadata-server-enabled': 'true'}
        assert spec['tolerations'] == [{'key': 'dedicated', 'operator': 'Equal',
                                        'value': 'apps', 'effect': 'NoSchedule'}]
        assert container['env'] == [{'name': 'DJANGO_SETTINGS_MODULE', 'value': 'config.settings'}]
        assert container['securityContext'] == {'runAsNonRoot': True}
        assert spec['securityContext'] == {'fsGroup': 1000}
        assert spec['affinity'] == {'nodeAffinity': {
            'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': [
                {'matchExpressions': [{'key': 'pool', 'operator': 'In', 'values': ['apps']}]}]}}}

    def test_empty_security_contexts_are_left_out(self):
        deployment = secret_manager_deployment()
        deployment.spec.template.spec.security_context = V1PodSecurityContext()
        deployment.spec.template.spec.containers[0].security_context = V1SecurityContext()
        spec = management_pod_overrides(deployment, '/bin/bash')['spec']
        assert 'securityContext' not in spec
        assert 'securityContext' not in spec['containers'][0]

    def test_tag_keeps_the_secret_manager_setup(self):
        spec = management_pod_overrides(
            secret_manager_deployment(), 'python manage.py check', 'abc123')['spec']
        assert spec['containers'][0]['image'] == 'registry.example.com/example-service:abc123'
        assert spec['containers'][0]['command'][0] == LOADER
        assert spec['serviceAccountName'] == 'example-service'


@pytest.mark.parametrize('image, expected', [
    ('registry.example.com/example-service:1.2.3', 'registry.example.com/example-service:new'),
    ('registry.example.com/example-service', 'registry.example.com/example-service:new'),
    ('registry.example.com:5000/example-service', 'registry.example.com:5000/example-service:new'),
    ('registry.example.com:5000/example-service:1.2.3', 'registry.example.com:5000/example-service:new'),
    ('registry.example.com/example-service:1.2.3@sha256:' + 'a' * 64, 'registry.example.com/example-service:new'),
    ('registry.example.com/example-service@sha256:' + 'a' * 64, 'registry.example.com/example-service:new'),
])
def test_retag_image(image, expected):
    assert retag_image(image, 'new') == expected


class TestBuildManagementCmd:
    def _build(self, deployment, cmd, tag=None, interactive=False):
        api = MagicMock()
        api.read_namespaced_deployment.return_value = deployment
        with patch('kubernetes.config.load_kube_config'), \
                patch('kubernetes.config.kube_config.KubeConfigMerger'), \
                patch('kubernetes.config.kube_config.KubeConfigLoader',
                      side_effect=ConfigException('no proxy-url')), \
                patch('kubernetes.client.AppsV1Api', return_value=api):
            result = build_management_cmd(
                {'project_name': 'example-service', 'namespace': 'example-service-staging'},
                cmd, tag, kube_context='example-context', interactive=interactive)
        api.read_namespaced_deployment.assert_called_once_with(
            'example-service', 'example-service-staging', pretty=False)
        return result

    def _overrides(self, cmd_line):
        arg = next(a for a in shlex.split(cmd_line) if a.startswith('--overrides='))
        return json.loads(arg[len('--overrides='):])

    def test_plain_command_line(self):
        cmd = self._build(plain_deployment(), 'python manage.py migrate')
        argv = shlex.split(cmd)
        assert argv[:-1] == [
            'kubectl', '--context', 'example-context', '--namespace', 'example-service-staging',
            'run', 'management', '--rm', '--attach', '--restart=Never', f'--image={IMAGE}']
        spec = self._overrides(cmd)['spec']
        assert 'volumes' not in spec
        assert spec['containers'][0]['stdin'] is False
        assert spec['containers'][0]['tty'] is False

    def test_interactive_shell(self):
        cmd = self._build(plain_deployment(), '/bin/bash', interactive=True)
        argv = shlex.split(cmd)
        assert '--stdin=true' in argv and '--tty=true' in argv
        assert '--attach' in argv and '--restart=Never' in argv
        container = self._overrides(cmd)['spec']['containers'][0]
        assert container['stdin'] is True and container['tty'] is True
        assert container['command'] == ['/bin/bash']

    def test_secret_manager_command_line(self):
        cmd = self._build(secret_manager_deployment(), 'python manage.py check')
        overrides = self._overrides(cmd)
        assert overrides['spec']['containers'][0]['command'][0] == LOADER
        assert overrides['spec']['serviceAccountName'] == 'example-service'

    def test_overrides_with_a_quote_stay_one_argument(self):
        deployment = plain_deployment()
        deployment.spec.template.spec.containers[0].env = [
            V1EnvVar(name='GREETING', value="it's")]
        cmd = self._build(deployment, '/bin/bash')
        assert self._overrides(cmd)['spec']['containers'][0]['env'][0]['value'] == "it's"
