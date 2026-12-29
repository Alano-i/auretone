# Auretone 本地开发预览与 Portainer 测试镜像直传 Makefile
# 用法：
#   make dev          启动本地热重载 + 前端零缓存开发预览（默认 http://127.0.0.1:8780/）
#   make p            本地打包测试镜像并直传替换 .env 中配置的 Portainer Stack（会确认后执行；自动化可加 YES=1）
#   make p-check      仅测试 .env 与 Portainer Stack 连通性及远端架构探测（dry-run）
#   make p-official   将 Portainer Stack 恢复为替换前记录的原镜像版本（无记录时提示确认切回官方 latest）
#   make test         运行本地 pytest 自动化测试套件

VENV ?= .venv
PYTHON := $(VENV)/bin/python
PIP := $(VENV)/bin/pip
UVICORN := $(VENV)/bin/uvicorn

HOST ?= 127.0.0.1
PORT ?= 8780
DATA_DIR ?= ./data
MUSIC_DIR ?= ./music
TEST_IMAGE ?=
IMAGE_FLAG := $(if $(strip $(TEST_IMAGE)),--image "$(strip $(TEST_IMAGE))",)
BUILDER ?=
YES ?=
YES_FLAG := $(if $(filter 1 true yes y YES,$(strip $(YES))),--yes,)

.PHONY: help venv dev p p-check p-official test

help:
	@echo "可用目标："
	@echo "  make dev          启动本地开发预览（前端 CSS/JS/HTML 禁用缓存即改即刷，后端热重载）"
	@echo "  make p            构建本地测试镜像直传替换 Portainer 运行中的实例（需输入 yes 确认，或加 YES=1）"
	@echo "  make p-check      预检 .env 与 Portainer 目标 Stack 连通性（不构建不部署）"
	@echo "  make p-official   将 Portainer Stack 恢复为替换前记录的原镜像（无记录时提示确认切回官方 latest）"
	@echo "  make test         运行 pytest 测试套件"

venv:
	@if [ ! -x "$(UVICORN)" ]; then \
		echo "==> 正在初始化本地虚拟环境 $(VENV) 并安装依赖…"; \
		python3 -m venv "$(VENV)"; \
		"$(PIP)" install -e ".[dev]"; \
	fi

# 启动本地开发调试预览（方便调前端页面：修改 frontend/* 后浏览器普通刷新立即生效；修改 backend/* 自动热重载）
# 可选覆盖参数示例：make dev PORT=8899 MUSIC_DIR="/Volumes/影音视界/音乐"
dev: venv
	@echo "==> 启动 Auretone 本地开发预览：http://$(HOST):$(PORT)/"
	@echo "    数据目录：$(DATA_DIR)  |  音乐目录：$(MUSIC_DIR)（前端静态资源已禁用缓存，保存后刷新即生效）"
	AURETONE_DATA_DIR="$(DATA_DIR)" \
	AURETONE_MUSIC_DIR="$(MUSIC_DIR)" \
	AURETONE_PORT="$(PORT)" \
	"$(UVICORN)" --app-dir . scripts.dev_app:create_dev_app --factory \
		--host "$(HOST)" --port "$(PORT)" \
		--reload --reload-dir backend

# 打包本地测试镜像并直传替换 Portainer Stack 中的版本（不推送任何外部镜像仓库）
p:
	@python3 scripts/deploy_portainer.py $(IMAGE_FLAG) $(YES_FLAG) $(if $(strip $(BUILDER)),--builder "$(strip $(BUILDER))",)

# 仅预检 .env 与 Portainer Stack 状态（不打包、不重启远端容器）
p-check:
	@python3 scripts/deploy_portainer.py $(IMAGE_FLAG) --dry-run

# 将 Portainer Stack 恢复为替换前记录的原镜像版本（无记录时经确认后切回官方 GHCR latest）
p-official:
	@python3 scripts/deploy_portainer.py --restore-official $(YES_FLAG)

test: venv
	@"$(VENV)/bin/pytest" -q
