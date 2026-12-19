"""
Contrato de CI da fase 3 do plano de segurança (S-06).

Trava, por teste, o que o workflow DEVE conter — o CI não pode regredir para
tags móveis, permissions amplas, ou perder a varredura de segredos. Baseado no
padrão de `tests/integration/test_ci_contrato.py` (sem PyYAML: parsing por
texto, o suficiente para as invariants).
"""
import re
from pathlib import Path
from typing import ClassVar

RAIZ = Path(__file__).resolve().parents[2]
CI = RAIZ / ".github" / "workflows" / "ci-cd.yaml"
CI_TEXTO = CI.read_text()

# Todas as actions usadas nos workflows, com o SHA mínimo esperado (prefixo).
# gitleaks e trivy NÃO estão aqui de propósito: rodam via binário oficial com
# checksum SHA-256 fixado no próprio workflow (a gitleaks-action exige license
# em repos de organização; a trivy-action teve as tags envenenadas em 03/2026).
# Os checksums dos binários são travados por TestChecksumsDeBinarios.
ACTIONS_FIXADAS = {
    "actions/checkout": "11d5960a326750d5838078e36cf38b85af677262",
    "actions/setup-python": "a26af69be951a213d495a4c3e4e4022e16d87065",
    "codecov/codecov-action": "ab904c41d6ece82784817410c45d8b8c02684457",
    "docker/setup-buildx-action": "8d2750c68a42422c14e847fe6c8ac0403b4cbd6f",
    "docker/login-action": "c94ce9fb468520275223c153574b00df6fe4bcc9",
    "docker/metadata-action": "c299e40c65443455700f0fdfc63efafe5b349051",
    "docker/build-push-action": "ca052bb54ab0790a636c9b5f226502c73d547a25",
    "azure/setup-helm": "bf6a7d304bc2fdb57e0331155b7ebf2c504acf0a",
}


class TestActionsFixadasPorSha:
    """Fase 3: actions por SHA, não por tag móvel."""

    def test_nenhuma_action_por_tag_movel(self):
        import re

        por_tag = [
            linha.strip()
            for linha in CI_TEXTO.splitlines()
            if re.search(r"uses:\s*\S+@v\d", linha)
        ]
        assert not por_tag, f"actions por tag móvel no CI: {por_tag}"

    def test_todas_as_actions_conhecidas_estao_por_sha(self):
        for acao, sha in ACTIONS_FIXADAS.items():
            assert f"uses: {acao}@{sha}" in CI_TEXTO, (
                f"{acao} não está fixada no SHA {sha[:12]}… (S-06)"
            )


class TestPermissionsMinimas:
    def test_permissions_global_read_only(self):
        """A permissão global do workflow é `contents: read` (least privilege)."""
        assert "permissions:\n  contents: read" in CI_TEXTO

    def test_build_tem_só_packages_write(self):
        """O job de build amplia SO para packages; não pede contents: write."""
        # Depois do comentário "Build & Push Images" começa o job de verdade.
        secao = CI_TEXTO.split("Build & Push Images")[1].split("strategy:")[0]
        assert "packages: write" in secao
        assert "contents: write" not in secao


class TestVarreruraDeSecretosNoCI:
    def _secao_build(self) -> str:
        """O trecho do workflow do job build-images, até o strategy."""
        return CI_TEXTO.split("Build & Push Images")[1].split("strategy:")[0]

    def test_job_de_security_scanning_existe(self):
        assert "security-scanning:" in CI_TEXTO, "CI sem varredura de segredos (S-06)"

    def test_gitleaks_no_pipeline(self):
        assert "gitleaks" in CI_TEXTO

    def test_pip_audit_no_pipeline(self):
        assert "pip-audit" in CI_TEXTO

    def test_build_depende_da_varredura(self):
        """Segredo encontrado = imagem não sai (o build espera o job de segurança)."""
        assert "security-scanning" in self._secao_build(), (
            "build-images não espera security-scanning: vazamento não bloqueia"
        )


class TestVarreruraDeImagemNoCI:
    """Fase 3 (S-06): varredura de CVE na imagem antes de publicar."""

    def _secao_scan(self) -> str:
        """O trecho do workflow do job scan-images, até o build & push.

        Âncora com \\n + indentação: 'scan-images:' também aparece num
        comentário do job de security-scanning, e split cego pegaria o
        trecho errado.
        """
        return CI_TEXTO.split("\n  scan-images:")[1].split("Build & Push")[0]

    def test_job_de_scan_images_existe(self):
        assert "scan-images:" in CI_TEXTO, "CI sem varredura de imagem (S-06)"

    def test_scan_usa_trivy_binario_com_checksum(self):
        """Trivy via binário oficial + checksum SHA-256 no workflow.

        A trivy-action teve as tags envenenadas em 03/2026 (75 de 76 com
        credential stealer); o binário fixado por checksum tira o wrapper da
        cadeia de confiança.
        """
        secao = self._secao_scan()
        assert "aquasecurity/trivy/releases/download" in secao
        assert (
            "1816b632dfe529869c740c0913e36bd1629cb7688bd5634f4a858c1d57c88b75" in secao
        ), "scan sem checksum do binário Trivy fixado"
        assert "sha256sum --check" in secao

    def test_build_espera_scan_de_imagem(self):
        """CVE crítico/alto na imagem = não publica no registry."""
        secao = CI_TEXTO.split("Build & Push Images")[1].split("strategy:")[0]
        assert "scan-images" in secao, (
            "build-images não espera scan-images: imagem vulnerável é publicada"
        )

    def test_scan_bloqueia_cve_alto(self):
        """A varredura tem exit-code 1 (falha o job em CVE crítico/alto)."""
        secao = self._secao_scan()
        assert "--exit-code 1" in secao
        assert "severity CRITICAL,HIGH" in secao

    def test_scan_nao_publica_imagem(self):
        """O scan constrói sem publicar: nada vai ao registry antes do veredito."""
        assert "push: false" in self._secao_scan()


class TestChecksumsDeBinariosDeSeguranca:
    """Binários de segurança rodando no CI devem ter a cadeia de confiança
    ancorada no checksum oficial — nem action wrapper, nem tag móvel."""

    EXPECTATIVAS: ClassVar[dict[str, tuple[str, str]]] = {
        # gitleaks 8.30.1 linux_x64 (release oficial, checksums.txt assinado
        # pelo goreleaser do upstream).
        "gitleaks": (
            "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
            "8.30.1",
        ),
        # Trivy 0.69.3 Linux-64bit: última versão íntegra (0.69.4-0.69.6
        # comprometidos no incidente de 03/2026).
        "trivy": (
            "1816b632dfe529869c740c0913e36bd1629cb7688bd5634f4a858c1d57c88b75",
            "0.69.3",
        ),
    }

    def test_checksum_e_versao_fixados_no_workflow(self):
        for nome, (sha, versao) in self.EXPECTATIVAS.items():
            assert sha in CI_TEXTO, f"checksum do {nome} ausente no ci-cd.yaml"
            assert versao in CI_TEXTO, f"versão do {nome} ausente no ci-cd.yaml"

    def test_download_confere_antes_de_executar(self):
        """O sha256sum --check vem ANTES do extract/execução nos dois."""
        for ocorrencia in re.findall(
            r"echo \"[0-9a-f]{64}  \w+\.tgz\" \| sha256sum --check", CI_TEXTO
        ):
            pos_check = CI_TEXTO.index(ocorrencia)
            pos_exec = CI_TEXTO.index("tar -xzf", pos_check)
            assert pos_exec > pos_check
        assert len(re.findall(r"sha256sum --check", CI_TEXTO)) >= 2

    def test_sem_action_de_terceiros_para_scan(self):
        """Nem gitleaks-action nem trivy-action no workflow (wrapper fora)."""
        assert "gitleaks/gitleaks-action" not in CI_TEXTO
        assert "aquasecurity/trivy-action" not in CI_TEXTO
