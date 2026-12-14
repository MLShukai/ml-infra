.PHONY: pve-base e2e-up e2e-test e2e-down

SHELL := /usr/bin/env bash
ARTIFACTS_DIR ?= artifacts
PVE_BASE_IMAGE ?= $(ARTIFACTS_DIR)/pve-base.qcow2
PVE_OVERLAY_IMAGE ?= $(ARTIFACTS_DIR)/pve-e2e.qcow2
PVE_ISO ?= $(ARTIFACTS_DIR)/proxmox-ve-auto.iso
PVE_PID_FILE ?= $(ARTIFACTS_DIR)/pve-e2e.pid
PVE_API_URL ?= https://127.0.0.1:8006/api2/json/version
PVE_SSH_PORT ?= 2222
E2E_SSH_KEY ?= $(ARTIFACTS_DIR)/e2e_id_ed25519
TOFU_DIR := e2e/tofu

pve-base:
	@mkdir -p "$(ARTIFACTS_DIR)"
	@if [ ! -f "$(PVE_ISO)" ]; then \
		docker run --rm -v "$(CURDIR):/work" -w /work debian:bookworm bash -ceu '\
			apt-get update && \
			apt-get install -y --no-install-recommends curl ca-certificates gnupg && \
			echo "deb http://download.proxmox.com/debian/pve bookworm pve-no-subscription" > /etc/apt/sources.list.d/pve.list && \
			curl -fsSL https://enterprise.proxmox.com/debian/proxmox-release-bookworm.gpg -o /etc/apt/trusted.gpg.d/proxmox-release-bookworm.gpg && \
			apt-get update && \
			apt-get install -y --no-install-recommends proxmox-auto-install-assistant xorriso && \
			proxmox-auto-install-assistant prepare-iso \
				--fetch-from iso \
				--answer-file e2e/answer.toml \
				--on-first-boot e2e/first-boot.sh \
				--output "$(PVE_ISO)"'; \
	fi
	@qemu-img create -f qcow2 "$(PVE_BASE_IMAGE)" 80G
	@qemu-system-x86_64 \
		-enable-kvm -cpu host -smp 8 -m 12288 \
		-drive file="$(PVE_BASE_IMAGE)",if=virtio,format=qcow2 \
		-cdrom "$(PVE_ISO)" -boot d \
		-netdev user,id=net0 \
		-device virtio-net-pci,netdev=net0 \
		-display none -serial mon:stdio

e2e-up:
	@test -f "$(PVE_BASE_IMAGE)" || (echo "Run 'make pve-base' first to create $(PVE_BASE_IMAGE)" && exit 1)
	@mkdir -p "$(ARTIFACTS_DIR)"
	@if [ ! -f "$(E2E_SSH_KEY)" ]; then \
		ssh-keygen -t ed25519 -N "" -f "$(E2E_SSH_KEY)" -C "ml-infra-e2e"; \
	fi
	@qemu-img create -f qcow2 -b "$(abspath $(PVE_BASE_IMAGE))" -F qcow2 "$(PVE_OVERLAY_IMAGE)"
	@qemu-system-x86_64 \
		-enable-kvm -cpu host -smp 8 -m 12288 \
		-drive file="$(PVE_OVERLAY_IMAGE)",if=virtio,format=qcow2 \
		-netdev user,id=net0,hostfwd=tcp:127.0.0.1:8006-:8006,hostfwd=tcp:127.0.0.1:$(PVE_SSH_PORT)-:22 \
		-device virtio-net-pci,netdev=net0 \
		-display none -daemonize -pidfile "$(PVE_PID_FILE)"
	@echo "Waiting for Proxmox VE API at $(PVE_API_URL)..."
	@for i in $$(seq 1 90); do \
		if curl -skf "$(PVE_API_URL)" >/dev/null 2>&1; then break; fi; \
		sleep 2; \
	done
	@curl -skf "$(PVE_API_URL)" >/dev/null
	@PVE_TOKEN=$$(ssh -o StrictHostKeyChecking=no -p $(PVE_SSH_PORT) root@127.0.0.1 "cat /root/pve-e2e-token.env"); \
	PUB_KEY=$$(cat "$(E2E_SSH_KEY).pub"); \
	TF_VAR_proxmox_api_token="$$PVE_TOKEN" \
	TF_VAR_ssh_public_key="$$PUB_KEY" \
		tofu -chdir="$(TOFU_DIR)" init -input=false && \
	TF_VAR_proxmox_api_token="$$PVE_TOKEN" \
	TF_VAR_ssh_public_key="$$PUB_KEY" \
		tofu -chdir="$(TOFU_DIR)" apply -auto-approve
	@echo "Provisioning E2E cluster (ML_GATES_ENV=test)..."
	@ML_GATES_ENV=test uv run mlgatectl machine sync || true

e2e-test:
	@ML_GATES_E2E=1 ML_GATES_ENV=test uv run pytest tests/e2e -v -m e2e

e2e-down:
	@mkdir -p "$(ARTIFACTS_DIR)/logs"
	@if [ -f "$(PVE_PID_FILE)" ]; then \
		scp -o StrictHostKeyChecking=no -P $(PVE_SSH_PORT) root@127.0.0.1:/var/log/syslog "$(ARTIFACTS_DIR)/logs/pve-syslog.log" 2>/dev/null || true; \
		kill "$$(cat "$(PVE_PID_FILE)")" 2>/dev/null || true; \
		rm -f "$(PVE_PID_FILE)"; \
	fi
	@rm -f "$(PVE_OVERLAY_IMAGE)"
