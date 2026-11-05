param(
    [ValidateSet('Release', 'Profile', 'Debug')]
    [string]$Configuration = 'Release'
)

$ErrorActionPreference = 'Stop'

$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$msbuild = & $vswhere -latest -products '*' -requires Microsoft.Component.MSBuild -find 'MSBuild\**\Bin\MSBuild.exe' | Select-Object -First 1
if (!$msbuild) {
    throw 'MSBuild not found. Is Visual Studio installed?'
}

$solutionDirectory = Join-Path $PSScriptRoot ''
& $msbuild (Join-Path $PSScriptRoot 'SceneViewer.vcxproj') `
    "/p:Configuration=$Configuration" /p:Platform=x64 "/p:SolutionDir=$solutionDirectory" /m
