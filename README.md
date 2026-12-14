# JumpServer 文件浏览器

通过 JumpServer 堡垒机浏览和下载远程服务器上的文件。

## 快速开始

```bash
# 1. 克隆项目
git clone https://github.com/GengCen-Qin/jump-file-browser.git
cd jump-file-browser

# 2. 配置 SSH（编辑 ~/.ssh/config，添加 Host jump 配置，见下文「前置条件」）

# 3. 启动服务
python3 backend/web_server.py

# 4. 浏览器打开 http://127.0.0.1:8765
```

如果堡垒机需要 TOTP 双因素认证，启动前设置取码命令：

```bash
export JFB_TOTP_CMD="oathtool --totp -b 你的种子"
python3 backend/web_server.py
```

## 原理

JumpServer 不支持标准 SFTP/SCP，本工具通过模拟终端交互实现文件访问：

1. SSH 登录堡垒机
2. 自动选择目标资产（支持 TOTP 双因素认证）
3. 进入远端 shell 后保持会话
4. 目录浏览：执行 `find` 命令解析输出
5. 文件下载：远端 `base64` 编码 → 本地解码 → md5 校验

## 前置条件

### 1. SSH 配置

在 `~/.ssh/config` 中配置堡垒机连接：

```
Host jump
    HostName <你的公司堡垒机地址>
    Port 2222
    User 你的用户名@公司域名
    IdentityFile ~/.ssh/你的密钥文件
    ControlMaster auto
    ControlPath ~/.ssh/controlmasters/%r@%h:%p
    ControlPersist 60m
```

确保能用 `ssh jump` 直接登录（会进入 JumpServer 菜单）。

### 2. TOTP 双因素认证（可选但推荐）

如果堡垒机连接资产时需要动态验证码，可以配置自动取码工具。

**安装 oathtool：**
```bash
# Debian/Ubuntu
sudo apt install oathtool

# macOS
brew install oath-toolkit

# CentOS/RHEL
sudo yum install oathtool
```

**配置取码命令：**

创建一个脚本（如 `~/.local/bin/get_totp_code`）：
```bash
#!/bin/bash
oathtool --totp -b '你的TOTP种子密钥'
```

确保脚本可执行：`chmod +x ~/.local/bin/get_totp_code`

然后在环境变量中包含该路径，或修改 `backend/jumpserver.py` 中的 `TOTP_CMD` 配置。

没有配置自动取码时，工具会提示手动输入验证码。

### 3. Python 环境

Python 3.7+，纯标准库，无第三方依赖。

## 安装

```bash
# 克隆或复制项目到本地
cd ~/.local/bin
git clone <项目地址> jump-file-browser
# 或直接复制目录

# 添加到 PATH（可选，方便启动）
echo 'export PATH="$HOME/.local/bin/jump-file-browser:$PATH"' >> ~/.bashrc
# 或添加到 shell 配置
```

## 使用

### 启动服务

```bash
# 直接运行
python3 ~/.local/bin/jump-file-browser/backend/web_server.py

# 或指定端口
JFB_PORT=9000 python3 ~/.local/bin/jump-file-browser/backend/web_server.py

# 或使用启动脚本（如果在 PATH 中）
jfb
jfb --port 9000
```

默认监听 `http://127.0.0.1:8765`

### 浏览器操作

1. 打开 http://127.0.0.1:8765
2. 左侧选择目标资产
3. 点击连接（首次可能需要等待认证）
4. 在路径栏输入或点击目录浏览文件
5. 点击文件右侧「下载」按钮

### 命令行 API（可选）

```bash
# 列出资产
curl http://127.0.0.1:8765/api/assets

# 连接资产
curl -X POST http://127.0.0.1:8765/api/connect \
  -H 'Content-Type: application/json' \
  -d '{"asset":"资产ID"}'

# 浏览目录
curl 'http://127.0.0.1:8765/api/browse?asset=资产ID&path=/home/user'

# 下载文件
curl 'http://127.0.0.1:8765/api/download?asset=资产ID&path=/home/user/file.txt' -o local.txt
```

## 限制

- 单文件下载限 10M 以内（base64 经 pty 传输的实际上限）
- 会话空闲 5 分钟后自动释放，下次操作重新登录
- 资产列表缓存 10 分钟
- 仅支持 Linux/macOS（依赖 pty）

## 故障排查

**连接失败**
- 确认 `ssh jump` 能直接登录
- 检查 SSH 密钥权限：`chmod 600 ~/.ssh/*.pem`
- 查看服务日志输出

**验证码取码失败**
- 确认取码命令可用：手动运行测试
- 检查 TOTP 种子是否正确
- 工具会自动等待 TOTP 窗口，如果仍失败可手动输入

**下载超时**
- 大文件（>5M）可能需要较长等待时间
- 检查网络连接稳定性
- 堡垒机可能有会话时长限制

## 文件结构

```
jump-file-browser/
├── jfb                    # 启动脚本
├── README.md              # 本文档
├── backend/
│   ├── jumpserver.py      # pty 会话核心（登录/认证/命令执行）
│   └── web_server.py      # HTTP API 服务
└── frontend/
    └── index.html         # Web UI
```

## 配置自定义取码命令

如果需要修改自动取码命令，编辑 `backend/jumpserver.py`：

```python
# 默认使用 get_totp_code 命令
TOTP_CMD = ["get_totp_code"]

# 或修改为你的命令
TOTP_CMD = ["your-custom-totp-command"]
```

## 安全说明

- 服务只监听 127.0.0.1，不对外暴露
- 所有操作复用你的 SSH 凭证，不会存储密码
- TOTP 种子存储在本地，工具只是调用取码命令
- 下载的文件经过 md5 校验，确保完整性

## 开发

核心逻辑在 `backend/jumpserver.py`：
- `JumpSession`：管理单个 pty 会话
- `SessionPool`：按资产维护会话池
- `exec()`：执行命令并解析标记间的输出

Web 层在 `backend/web_server.py`：
- `/api/assets`：解析堡垒机菜单获取资产列表
- `/api/browse`：执行 find 命令解析目录
- `/api/download`：base64 传输 + md5 校验