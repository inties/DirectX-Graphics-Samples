param(
    [ValidateSet('Release', 'Profile')]
    [string]$Configuration = 'Release',
    [switch]$RecordCsv
)

$ErrorActionPreference = 'Stop'
$viewerDirectory = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\Build\x64\$Configuration\Output\SceneViewer"))
$viewer = Join-Path $viewerDirectory 'SceneViewer.exe'
$scene = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\Assets\Bistro\prepared\bistro.gltf'))

if (!(Test-Path -LiteralPath $viewer)) {
    throw "Build MiniEngine/SceneViewer/SceneViewer.vcxproj in $Configuration x64 first."
}
if (!(Test-Path -LiteralPath $scene)) {
    throw 'Run python Assets/Bistro/prepare.py first.'
}

Push-Location -LiteralPath $viewerDirectory
try {
    $profileDirectory = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\tmp\sceneviewer-profile'))
    & $viewer -model $scene -speed 5 -profile-dir $profileDirectory -profile-csv ([int]$RecordCsv.IsPresent)
}
finally {
    Pop-Location
}
