# Copyright (C) 2026 chatvault-mcp contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# Exercise only function definitions with synthetic OCR. No native clicks or keys.
param([string]$Adapter)
$ErrorActionPreference = "Stop"
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    (Resolve-Path $Adapter).Path, [ref]$null, [ref]$errors)
if ($errors.Count) { throw $errors[0] }
$allowed = @("U", "Open-ViewerFromImage", "Get-LineScreenPoint", "Find-TransferLabel", "Assert-FileTransfer", "Open-FileTransfer",
    "Get-OcrTextLower", "Test-AnyText", "Get-GroupNameGuess", "Handle-JoinSurface")
foreach ($node in $ast.EndBlock.Statements) {
    if ($node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $allowed -contains $node.Name) {
        . ([scriptblock]::Create($node.Extent.Text))
    }
}
function Write-DebugLog {}
function Focus-Window {}
function Assert-Foreground {}
function Invoke-WindowOcr { return $script:ocr }
function Set-PreviewReason { $script:attempts++; if ($null -eq $script:verified) { throw "Focus lost" }; return $script:verified }
function New-Line($text, $x, $y) { return @{Text=$text; X=$x; Y=$y; W=105; H=15} }
function Expect-Stop($action, $expected) {
    try { & $action } catch {
        if ($_.Exception.Message -eq $expected) { return }
        throw
    }
    throw "Expected stop: $expected"
}
$ocr = @{Rect=@(0,0,1000,800); Lines=@((New-Line "File Transfer test" 120 130))}
Expect-Stop { Open-FileTransfer 1 1 } "Cannot locate File Transfer in sidebar"
$ocr.Lines = @((New-Line "File Transfer" 120 130), (New-Line "File Transfer" 350 330))
Expect-Stop { Assert-FileTransfer 1 } "Cannot confirm File Transfer header"
$ocr.Lines += (New-Line "File Transfer" 350 30)
Assert-FileTransfer 1
$ocr.Rect = @(0,0,2000,1200)
# The text from the chat body now overlaps the possible sidebar region.
Expect-Stop { Assert-FileTransfer 1 } "Ambiguous File Transfer label"
$ocr.Lines = @($ocr.Lines[0], $ocr.Lines[2])
Assert-FileTransfer 1
$ocr.Lines[1].X = 130
Expect-Stop { Assert-FileTransfer 1 } "Cannot confirm File Transfer header"
$ocr.Lines[1].X = 350
$ocr.Lines += (New-Line "File Transfer" 140 240)
Expect-Stop { Open-FileTransfer 1 1 } "Ambiguous File Transfer label"
function Check-Preview($text, $kind, $status, $calls) {
    $script:attempts = 0
    $script:ocr = @{Text=$text; Lines=@((New-Line $text 50 50))}
    $result = Handle-JoinSurface @{Kind=$kind; Hwnd=1} "Synthetic reason" $false
    if ($result.Status -ne $status -or $result.Submitted -ne $false -or $script:attempts -ne $calls) {
        throw "Wrong preview outcome for $kind / $text"
    }
}
$verified = $true
Check-Preview "System busy" "appex" "failed" 0
Check-Preview "Enter a message" "appex" "unclear" 0
Check-Preview "Apply to join" "main" "unclear" 0
Check-Preview "Apply to join" "appex" "pending" 1
$verified = $false
Check-Preview "Apply to join" "weixin" "unclear" 1
$verified = $null
Check-Preview "Apply to join" "appex" "unclear" 1
# Reject focus changes before any native click. The native click type is never loaded.
function Assert-Foreground { throw "Lost test focus" }
Expect-Stop { Open-ViewerFromImage 1 1 @(10,20) } "Lost test focus"
foreach ($label in @("Enter a message", "Apply to join")) {
    $ocr = @{Rect=@(0,0,1000,800); Text=$label; Lines=@((New-Line $label 50 50))}
    Expect-Stop { Handle-JoinSurface @{Kind="appex"; Hwnd=1} "Synthetic reason" $true } "Lost test focus"
}
Write-Output "Preview checks passed"
