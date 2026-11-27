#Requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter()]
    [string]$InitialDirectory
)

$ErrorActionPreference = 'Stop'
$dialog = $null
$owner = $null

try {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.Application]::EnableVisualStyles()

    $dialog = [System.Windows.Forms.FolderBrowserDialog]::new()
    $dialog.Description = '选择模型工作台项目目录'
    $dialog.ShowNewFolderButton = $true
    $dialog.UseDescriptionForTitle = $true

    if ($InitialDirectory -and [System.IO.Directory]::Exists($InitialDirectory)) {
        $dialog.SelectedPath = [System.IO.Path]::GetFullPath($InitialDirectory)
    }

    # The panel service normally runs without a console window. Give the
    # native picker a tiny top-most owner so it appears in the current desktop
    # session instead of being hidden behind Codex, DSH or a browser window.
    $owner = [System.Windows.Forms.Form]::new()
    $owner.ShowInTaskbar = $false
    $owner.TopMost = $true
    $owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
    $owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedToolWindow
    $owner.Width = 1
    $owner.Height = 1
    $owner.Opacity = 0
    $owner.Show()
    $owner.Activate()

    $result = $dialog.ShowDialog($owner)
    if ($result -eq [System.Windows.Forms.DialogResult]::OK -and $dialog.SelectedPath) {
        $project = [System.IO.Path]::GetFullPath($dialog.SelectedPath)
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        [Console]::Out.WriteLine((@{ status = 'selected'; project = $project } | ConvertTo-Json -Compress))
    }
    else {
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        [Console]::Out.WriteLine((@{ status = 'cancelled' } | ConvertTo-Json -Compress))
    }
}
catch {
    [Console]::Error.WriteLine('无法打开 Windows 文件夹选择窗口。')
    exit 1
}
finally {
    if ($dialog) { $dialog.Dispose() }
    if ($owner) {
        $owner.Close()
        $owner.Dispose()
    }
}
