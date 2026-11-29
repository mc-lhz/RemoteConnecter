// 页面切换逻辑
document.addEventListener('DOMContentLoaded', function() {
    const currentTime = document.getElementById('currentTime');

    // 更新当前时间
    function updateTime() {
        const now = new Date();
        const timeStr = now.toLocaleTimeString('zh-CN');
        if (currentTime) {
            currentTime.textContent = timeStr;
        }
    }

    // 获取所有可切换标签的按钮与页面
    const allNavButtons = document.querySelectorAll('.nav-item, .nav-btn');
    const allTabs = document.querySelectorAll('.tab-content');

    // iframe 延迟到首次进入对应 tab 时再加载
    function loadTabFrame(tabId) {
        const frame = document.querySelector('#' + tabId + ' iframe[data-src]');
        if (frame && !frame.getAttribute('src')) {
            frame.src = frame.getAttribute('data-src');
        }
    }

    // 切页: navButton 为空时保持当前底部导航高亮 (用于内嵌页返回等场景)
    function activateTab(targetTabId, navButton) {
        const target = document.getElementById(targetTabId);
        if (!target) { return; }
        if (navButton) {
            allNavButtons.forEach(btn => btn.classList.remove('active'));
            navButton.classList.add('active');
        }
        allTabs.forEach(tab => tab.classList.remove('active'));
        target.classList.add('active');
        loadTabFrame(targetTabId);
    }

    // 页面切换功能 (同时处理侧边栏和底部导航)
    function setupTabSwitching() {
        allNavButtons.forEach(button => {
            button.addEventListener('click', function() {
                activateTab(this.getAttribute('data-tab'), this);
            });
        });
    }

    // 命令执行功能
    function setupCommandExecution() {
        const executeBtn = document.querySelector('.execute-btn');
        const commandInput = document.querySelector('.command-input');
        const outputDiv = document.querySelector('.output');

        if (executeBtn && commandInput && outputDiv) {
            executeBtn.addEventListener('click', function() {
                const command = commandInput.value.trim();

                if (!command) {
                    alert('请输入有效命令');
                    return;
                }
                // 发送POST请求到后端执行命令
                $.post('/api/command', { cmd: command }, function(data) {
                    outputDiv.innerHTML = data;
                });

                commandInput.value = ''; // 清空输入
            });

            // 允许按Enter键执行
            commandInput.addEventListener('keypress', function(e) {
                if (e.key === 'Enter') {
                    executeBtn.click();
                }
            });
        }
    }

    // 远程控制按钮 + 内嵌页返回/全屏
    function setupInteractiveButtons() {
        const remoteNav = document.querySelector('.nav-btn[data-tab="remote"]');

        document.querySelectorAll('.control-btn').forEach(btn => {
            btn.addEventListener('click', function() {
                // 优先用 data-action, 兼容旧文案缓存
                const action = this.getAttribute('data-action') || this.querySelector('span').textContent;
                if (action === 'screen' || action === '实时屏幕') {
                    window.location.href = '/screenshot';
                } else if (action === 'monitor' || action === '系统面板' || action === '系统面板 (beta)') {
                    activateTab('monitor', remoteNav);
                } else if (action === 'filemanager' || action === '文件管理' || action === '文件管理(beta)') {
                    activateTab('filemanager', remoteNav);
                }
            });
        });

        document.querySelectorAll('[data-back]').forEach(btn => {
            btn.addEventListener('click', function() {
                const targetTabId = this.getAttribute('data-back');
                const navButton = document.querySelector('.nav-btn[data-tab="' + targetTabId + '"]');
                activateTab(targetTabId, navButton);
            });
        });

        document.querySelectorAll('[data-fullscreen]').forEach(btn => {
            btn.addEventListener('click', function() {
                window.open(this.getAttribute('data-fullscreen'), '_blank');
            });
        });
    }

    // 初始化所有功能
    updateTime();
    setupTabSwitching();
    setupCommandExecution();
    setupInteractiveButtons();

    // 每秒更新时间
    setInterval(updateTime, 1000);
});
