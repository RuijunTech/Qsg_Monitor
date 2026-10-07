#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# build-aggregation.sh  ·  本地构建聚合层（quote-ingest + 信号 .so）
#
# 为什么需要这个脚本：qsg-aggregation 的 Cargo.toml 里是相对路径依赖，
# 要求三棵树并排存在：
#   <build>/qsg-aggregation/crates/quote-ingest
#     ../../../hlib_rs/{src/signal,src/market_data_types}   ← hlib_rs 源码
#     ../../../../live-quote/rust-src                        ← quotedb（MDBX 只读）
#   外加 ../Qsg_Monitor/signal-code-spec/rust（本仓库）
# 本机没有 rust 工具链、也没有 /home/hlib_rs、/home/live-quote，所以脚本
# 在 $HOME/qbuild 下搭一套等价布局，构建产物写回本仓库 target/release，
# 与 service/.env.dev 的 QUOTE_INGEST_BIN 保持一致。
#
# 用法：bash scripts/build-aggregation.sh
# ─────────────────────────────────────────────────────────────────
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
QSG_SRC="${QSG_SRC:-$HOME/qsg-aggregation}"
BUILD_DIR="${BUILD_DIR:-$HOME/qbuild}"
HLIB_DIR="$BUILD_DIR/hlib_rs"
LIVE_QUOTE_SRC="${LIVE_QUOTE_SRC:-$HOME/live-quote/rust-src}"
TARGET_DIR="$QSG_SRC/target"
HLIB_REPO="huajun1983/hlib_rs"
HLIB_BRANCH="${HLIB_BRANCH:-master}"

# ── 0. rust 工具链 ────────────────────────────────────────────────
if ! command -v cargo >/dev/null 2>&1; then
    export PATH="$HOME/.cargo/bin:$PATH"
fi
if ! command -v cargo >/dev/null 2>&1; then
    echo "✗ 未找到 cargo。安装（直连 static.rust-lang.org 很慢，用 USTC 镜像）："
    echo "    curl -sSfL -o /tmp/rustup-init https://mirrors.ustc.edu.cn/rust-static/rustup/dist/x86_64-unknown-linux-gnu/rustup-init"
    echo "    chmod +x /tmp/rustup-init && RUSTUP_DIST_SERVER=https://mirrors.ustc.edu.cn/rust-static \\"
    echo "      RUSTUP_UPDATE_ROOT=https://mirrors.ustc.edu.cn/rust-static/rustup /tmp/rustup-init -y --profile minimal --default-toolchain stable"
    exit 1
fi
echo "▶ cargo $(cargo --version)"

# ── 1. hlib_rs：SSH clone 在本机不稳，走 gh token 拉 tarball ──────
if [[ ! -f "$HLIB_DIR/src/signal/Cargo.toml" ]]; then
    echo "▶ 拉取 hlib_rs（$HLIB_REPO@$HLIB_BRANCH）..."
    mkdir -p "$BUILD_DIR"
    if command -v gh >/dev/null 2>&1 && gh auth token >/dev/null 2>&1; then
        T=$(gh auth token)
        curl -sL --retry 5 --retry-all-errors --retry-delay 3 \
            -H "Authorization: token $T" \
            -o /tmp/hlib_rs.tar.gz \
            "https://codeload.github.com/$HLIB_REPO/tar.gz/refs/heads/$HLIB_BRANCH"
        # 只解源码：vendor/(~200MB 离线依赖)与 release/(历史包)不参与本构建
        rm -rf "$BUILD_DIR/hlib_rs"; mkdir -p "$BUILD_DIR/hlib_rs"
        tar -xzf /tmp/hlib_rs.tar.gz -C "$BUILD_DIR/hlib_rs" --strip-components=1 \
            --exclude='vendor' --exclude='release' --exclude='.venv' --exclude='target' --exclude='.git'
    else
        echo "✗ 无 gh token（hlib_rs 是私有库）。请先 gh auth login，或手动把 hlib_rs 放到 $HLIB_DIR"
        exit 1
    fi
fi
echo "▶ hlib_rs: $(git -C "$HLIB_DIR" rev-parse --short HEAD 2>/dev/null || echo '已就位')"

# ── 2. quotedb（MDBX 只读）：live-quote 未开源，需已有源码副本 ────
if [[ ! -f "$LIVE_QUOTE_SRC/Cargo.toml" ]]; then
    echo "✗ 缺少 quotedb 源码：$LIVE_QUOTE_SRC"
    echo "  它是 live-quote 随 Release 发布的 rust-src，需从发布包/其他机器拷贝。"
    exit 1
fi

# ── 3. 构建副本（不动工作区：qsg-aggregation 常有未提交改动）─────
echo "▶ 同步构建副本 $BUILD_DIR/qsg-aggregation"
rm -rf "$BUILD_DIR/qsg-aggregation"
cp -a "$QSG_SRC" "$BUILD_DIR/qsg-aggregation"
rm -rf "$BUILD_DIR/qsg-aggregation/.git" "$BUILD_DIR/qsg-aggregation/target"
ln -sfn "$REPO_ROOT" "$BUILD_DIR/Qsg_Monitor"   # 满足 ../Qsg_Monitor/signal-code-spec/rust

# ── 4. 构建 ──────────────────────────────────────────────────────
echo "▶ cargo build --release（{signal,market_data_types} 走 hlib_rs）"
cd "$BUILD_DIR/qsg-aggregation"
CARGO_TARGET_DIR="$TARGET_DIR" cargo build --release

echo ""
echo "✓ 产物（与 service/.env.dev 的 QUOTE_INGEST_BIN/SIGNALS 对应）："
ls -lh "$TARGET_DIR/release/quote-ingest" \
       "$TARGET_DIR/release/market-ingest" \
       "$TARGET_DIR/release/libkline_signal.so" \
       "$TARGET_DIR/release/libseal_signal.so"

# ── 5. 因子宿主二进制（hlib_rs 构建产物）────────────────────────
# qsg-signal-live 是 hlib_rs 的交付物，本脚本不编它的依赖树（hlib 的 vendor/
# 未随源码拉取）。若本机已有构建产物则拷到同一目录，保证两二进制成对部署。
HOST_SRC="${QSG_SIGNAL_LIVE_SRC:-$HOME/qbuild/hlib_rs/target/release/qsg-signal-live}"
if [[ -x "$HOST_SRC" ]]; then
    cp -f "$HOST_SRC" "$TARGET_DIR/release/qsg-signal-live"
    echo "✓ 已拷贝宿主：$TARGET_DIR/release/qsg-signal-live"
else
    echo "  ⚠ 未找到宿主二进制：$HOST_SRC"
    echo "  因子链路需先构建 hlib_rs 的 qsg-signal-live 并拷贝到 $TARGET_DIR/release/（或设 QSG_SIGNAL_LIVE_SRC）"
    echo "  构建：cd <hlib_rs> && cargo build --release -p qsg-signal-live"
fi
echo ""
echo "重启后端即可自动拉起两条链路："
echo "  链路一 quote-ingest（封板/K线）· 链路二 qsg-signal-live→market-ingest（因子）"
echo "  kill \$(cat $REPO_ROOT/logs/backend.pid)  # 再按 scripts/start-dev.sh 方式启动"
