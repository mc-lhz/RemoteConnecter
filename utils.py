# -*- coding: utf-8 -*-

# 软件版本号
VERSION = 'v1.7.3'

"""工具库 — 路径适配、环境检测、文件浏览、自动更新"""

import os
import sys
import subprocess
import tempfile
import re
import threading, time
from urllib.parse import urlparse
import requests
import Logcat
Log = Logcat.Logcat()

import shutil


def getVersion():
    return VERSION


def resourcePath(relativePath):
    """获取资源的绝对路径，兼容 PyInstaller 打包"""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relativePath)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relativePath)


def isPackaged():
    """是否在 PyInstaller 打包环境中运行"""
    return hasattr(sys, '_MEIPASS') or getattr(sys, 'frozen', False)

def cleanupMeiFolders():
    """启动时自动清理 %TEMP% 下已无实例使用的 _MEI* 残留目录。

    占用判定(实测验证): 独占打开探测对运行实例已加载 DLL 的 image
    section 映射无效(可成功打开但删除被拒), 故用删除探测:
    尝试删除目录内 python3*.dll —— 运行实例必然映射它, os.remove
    必然 PermissionError(无损); 死实例可删(反正整目录都要删)。
    """
    if not isPackaged() or sys.platform != 'win32':
        Log.i('缓存清除', '当前环境不是打包环境, 不执行 _MEI 目录清理')
        return 0

    tempDir = TEMP_DIR
    selfMei = getattr(sys, '_MEIPASS', None)

    cleanedCount = 0
    try:
        entries = os.listdir(tempDir)
    except OSError:
        return 0

    for name in entries:
        if not name.startswith('_MEI'):
            continue
        candidatePath = os.path.join(tempDir, name)
        if not os.path.isdir(candidatePath):
            continue
        # 统一路径比较是否为自身运行中的 _MEI 目录
        if selfMei and os.path.normcase(candidatePath) == os.path.normcase(selfMei):
            continue
        # 删除探测: 尝试删 python3*.dll, 被拒=有实例在用
        inUse = False
        try:
            for dllName in os.listdir(candidatePath):
                if dllName.lower().startswith('python3') and dllName.lower().endswith('.dll'):
                    try:
                        os.remove(os.path.join(candidatePath, dllName))
                    except OSError:
                        inUse = True
                    break
        except OSError:
            continue
        # 如果目录未被占用实例, 则删除
        if inUse:
            Log.d('缓存清除', f'目录 {candidatePath} 仍被运行实例占用, 跳过')
            continue
        try:
            shutil.rmtree(candidatePath, ignore_errors=True)
            cleanedCount += 1
            Log.d('缓存清除', f'已删除 _MEI 残留目录 {candidatePath}')
        except Exception:
            Log.e('缓存清除', f'删除 _MEI 目录 {candidatePath} 失败')

    Log.i('缓存清除', f'已清理 {cleanedCount} 个 _MEI 残留目录')
    return cleanedCount


def getPythonVersion():
    """获取 Python 版本字符串"""
    return sys.version


def getAvailableDrives():
    """获取系统中所有可用驱动器 (Windows 盘符 / Linux 挂载点)"""
    if sys.platform != 'win32':
        import psutil
        try:
            drives = sorted({p.mountpoint for p in psutil.disk_partitions(all=False) if p.mountpoint})
        except Exception:
            drives = []
        if '/' not in drives:
            drives.insert(0, '/')
        return drives
    drives = []
    for drive in range(ord('A'), ord('Z') + 1):
        driveName = chr(drive) + ':\\'
        if os.path.exists(driveName):
            drives.append(driveName)
    return drives


def getFileList(path):
    """获取指定路径下的文件和文件夹列表（已排序）"""
    fileList = []
    try:
        items = os.listdir(path)
    except PermissionError:
        return fileList

    for item in items:
        fullPath = os.path.join(path, item)
        if os.path.isdir(fullPath):
            fileList.append({'type': 'folder', 'path': fullPath, 'name': item.lower()})
        elif os.path.isfile(fullPath):
            fileList.append({'type': 'file', 'path': fullPath, 'name': item.lower()})

    fileList.sort(key=lambda x: (0 if x['type'] == 'folder' else 1, x['name']))
    return fileList


def getFileJson(path):
    """构建文件浏览的 JSON 结构（含父路径、当前路径、文件列表）"""
    fileJson = {}
    parent = os.path.dirname(path)

    if path == '/' and sys.platform == 'win32':
        fileJson['parentPath'] = '/'
        fileJson['currentPath'] = '/'
        fileJson['fileList'] = [
            {'type': 'folder', 'path': drive} for drive in getAvailableDrives()
        ]
    else:
        fileJson['parentPath'] = '/' if (parent and parent == path) else parent
        fileJson['currentPath'] = path
        fileJson['fileList'] = getFileList(path)

    return fileJson


def getFilenameFromHeader(response):
    cd = response.headers.get('Content-Disposition')
    if cd:
        match = re.search(r'filename="?([^"]+)"?', cd)
        if match:
            return match.group(1)
    return None


def remoteDownload(url, saveDir):
    # 下载文件, stream=True 用于大文件下载
    response = requests.get(url, timeout=10, stream=True, verify=False, proxies={'http': None, 'https': None})
    response.raise_for_status()
    # 保存文件
    # 优先从响应头获取文件名
    fileName = getFilenameFromHeader(response)
    # 如果响应头没有文件名，从 URL 提取文件名
    if not fileName:
        fileName = os.path.basename(urlparse(url).path)
    # 构建保存路径
    savePath = os.path.join(saveDir, fileName)
    try:
        with open(savePath, 'wb') as f:
            f.write(response.content)
            return True, savePath
    except Exception as e:
        return False, str(e)


# ===== 全局变量定义 =====
TEMP_DIR = tempfile.gettempdir()
UPDATER_FILE_NAME = 'RemoteConnecterUpdater.exe' if sys.platform == 'win32' else 'RemoteConnecterUpdater'
UPDATE_BAT_NAME = 'RemoteConnecterUpdate.bat' if sys.platform == 'win32' else 'RemoteConnecterUpdate.sh'
UPDATE_LOG_NAME = 'RemoteConnecterUpdate.log'
UPDATER_PATH = os.path.join(TEMP_DIR, UPDATER_FILE_NAME)


def startUpdate(updaterPath, mainExe, testDownload=False):
    """
    使用exe更新
    Args:
        updaterPath: 更新包路径
        mainExe: 主程序路径
        testDownload: 是否测试模式（默认False）
    Returns:
        tuple: (success: bool, message: str)
    """
    if sys.platform != 'win32':
        # Linux 最小可用更新: 生成 /bin/sh 替换脚本, 等旧 PID 退出 -> 原子替换 -> 重启 -> 自删除
        if testDownload or not isPackaged():
            Log.w('更新', 'Linux 开发环境仅下载 / 自动更新仅支持打包可执行文件')
            return True, '开发环境，仅下载'
        target = os.path.abspath(mainExe)
        updater = os.path.abspath(updaterPath)
        scriptPath = os.path.join(TEMP_DIR, UPDATE_BAT_NAME)
        logPath = os.path.join(TEMP_DIR, UPDATE_LOG_NAME)
        oldPid = os.getpid()
        with open(scriptPath, 'w', encoding='utf-8') as f:
            f.write(f'''#!/bin/sh
log="{logPath}"
echo "[$(date)] update started pid={oldPid}" >> "$log"
while kill -0 {oldPid} 2>/dev/null; do sleep 0.5; done
sleep 0.5
if cp -f "{updater}" "{target}.new" >> "$log" 2>&1 && mv -f "{target}.new" "{target}" >> "$log" 2>&1; then
    chmod +x "{target}"
    echo "[$(date)] replaced, restarting" >> "$log"
    cd "{os.path.dirname(target)}"
    nohup "{target}" >/dev/null 2>&1 &
else
    rm -f "{target}.new"
    echo "[$(date)] replace failed" >> "$log"
fi
rm -f "$0"
''')
        os.chmod(scriptPath, 0o755)
        subprocess.Popen(['/bin/sh', scriptPath], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Log.i('更新', f'启动 Linux 更新脚本: {scriptPath}')
        return True, '更新成功'

    if not testDownload:
        batchPath = os.path.join(TEMP_DIR, UPDATE_BAT_NAME)
        logPath = os.path.join(TEMP_DIR, UPDATE_LOG_NAME)
        with open(batchPath, 'w', encoding='utf-8') as f:
            f.write(f'''@echo off
:: ================================================
::  RemoteConnecter 自动更新脚本
::  流程：等待旧进程退出 -> 复制新文件 -> 启动新进程 -> 自删除
:: ================================================

chcp 65001 >nul
set "log={logPath}"

:: 记录更新开始信息
echo [%date% %time%] update started >> "%log%"
echo pid={os.getpid()} >> "%log%"
echo updater={updaterPath} >> "%log%"
echo target={mainExe} >> "%log%"

:: ================================================
:: 阶段1：等待旧进程退出（确保文件可被覆盖）
:: ================================================
:wait
tasklist /FI "PID eq {os.getpid()}" /NH 2>nul | findstr "{os.getpid()}" >nul
if not errorlevel 1 (
    echo [%time%] waiting for old process... >> "%log%"
    ping 127.0.0.1 -n 3 >nul
    goto wait
)
echo [%time%] old process exited >> "%log%"

ping 127.0.0.1 -n 4 >nul

:: ================================================
:: 阶段2：复制更新包到目标位置
:: ================================================
echo [%time%] copying... >> "%log%"
copy /Y "{updaterPath}" "{mainExe}" >> "%log%" 2>&1
if errorlevel 1 (
    echo [%time%] copy failed, retrying... >> "%log%"
    ping 127.0.0.1 -n 6 >nul
    copy /Y "{updaterPath}" "{mainExe}" >> "%log%" 2>&1
)
echo [%time%] copy exit code: %errorlevel% >> "%log%"

:: ================================================
:: 阶段4：启动新程序（explorer.exe = ShellExecute = 等效双击）
:: ================================================
echo [%time%] starting new exe... >> "%log%"
explorer.exe "{mainExe}"
echo [%time%] start done, errorlevel=%errorlevel% >> "%log%"

ping 127.0.0.1 -n 2 >nul
del "%~f0"
''')

        Log.i('更新', f'启动更新脚本: {batchPath}')

        subprocess.Popen(
            f'start /b "" "{batchPath}"',
            shell=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            cwd=TEMP_DIR,
        )

        return True, "更新成功"

    else:
        Log.w('更新', '开发环境，仅下载')
        return True, "开发环境，仅下载"


def localUpdate(updaterFileObject, mainExe=None, testDownload=None):
    """
    本地更新
    Args:
        updaterFileObject: 更新包文件对象
        mainExe: 主程序路径（默认使用 sys.executable）
        testDownload: 是否测试模式（None=自动判断打包环境）
    Returns:
        tuple: (success: bool, message: str)
    """
    if mainExe is None:
        mainExe = sys.executable
    if testDownload is None:
        testDownload = not isPackaged()
    updaterFileObject.save(UPDATER_PATH)
    updateResult = startUpdate(UPDATER_PATH, mainExe, testDownload)
    return updateResult


def remoteUpdate(updateUrl):
    """
    检查更新并执行自动更新（无脚本版本）

    Args:
        updateUrl: 更新文件下载地址

    Returns:
        tuple: (success: bool, message: str)
    """
    testDownload = False
    mainExe = sys.executable
    if not updateUrl:
        return False, "更新地址不能为空"

    if not isPackaged():
        testDownload = True

    try:
        Log.i('更新', f'正在下载: {updateUrl}')
        try:
            response = requests.get(updateUrl, timeout=30, verify=False)
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            Log.e('更新', f'下载失败: {e}')
            return False, f"下载失败: {str(e)}"

        with open(UPDATER_PATH, 'wb') as f:
            f.write(response.content)

        Log.i('更新', f'下载完成: {UPDATER_PATH}')
        updateResult = startUpdate(UPDATER_PATH, mainExe, testDownload)
        return updateResult
    except Exception as e:
        Log.e('更新', f'失败: {e}')
        return False, f"更新失败: {str(e)}"



if __name__ == '__main__':
    pass