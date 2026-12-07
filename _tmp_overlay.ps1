param(
    [Parameter(Mandatory = $true)][string]$Json,
    [Parameter(Mandatory = $true)][string]$Out,
    [double]$Scale = 1.0,
    [double]$X0 = 0, [double]$Y0 = 0, [double]$X1 = 0, [double]$Y1 = 0
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing

$d = Get-Content $Json -Raw -Encoding UTF8 | ConvertFrom-Json
$dir = Split-Path $Json -Parent
$img = Join-Path $dir $d.imagePath
$src = [System.Drawing.Image]::FromFile($img)
if ($X1 -le 0) { $X1 = $src.Width }
if ($Y1 -le 0) { $Y1 = $src.Height }
$cw = $X1 - $X0; $ch = $Y1 - $Y0
$W = [int]($cw * $Scale); $H = [int]($ch * $Scale)
$canvas = New-Object System.Drawing.Bitmap $W, $H
$g = [System.Drawing.Graphics]::FromImage($canvas)
$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$g.DrawImage($src, (New-Object System.Drawing.Rectangle 0, 0, $W, $H), (New-Object System.Drawing.Rectangle ([int]$X0), ([int]$Y0), ([int]$cw), ([int]$ch)), [System.Drawing.GraphicsUnit]::Pixel)
$src.Dispose()

$font = New-Object System.Drawing.Font('Consolas', 13, [System.Drawing.FontStyle]::Bold)
$palette = @(
    [System.Drawing.Color]::FromArgb(255, 0, 255, 0),
    [System.Drawing.Color]::FromArgb(255, 255, 60, 60),
    [System.Drawing.Color]::FromArgb(255, 60, 160, 255),
    [System.Drawing.Color]::FromArgb(255, 255, 200, 0),
    [System.Drawing.Color]::FromArgb(255, 255, 0, 255),
    [System.Drawing.Color]::FromArgb(255, 0, 255, 255)
)
$byLabel = @{}
$i = 0
foreach ($s in $d.shapes) {
    if (-not $byLabel.ContainsKey($s.label)) { $byLabel[$s.label] = $palette[$i % $palette.Count]; $i++ }
    $col = $byLabel[$s.label]
    $pts = @()
    foreach ($p in $s.points) { $pts += New-Object System.Drawing.PointF ([single](($p[0] - $X0) * $Scale)), ([single](($p[1] - $Y0) * $Scale)) }
    $pen = New-Object System.Drawing.Pen $col, 3
    $g.DrawPolygon($pen, $pts)
    $minX = ($pts | Measure-Object X -Minimum).Minimum
    $minY = ($pts | Measure-Object Y -Minimum).Minimum
    $g.DrawString($s.label, $font, (New-Object System.Drawing.SolidBrush $col), [single]$minX, [single]([Math]::Max(0, $minY - 18)))
    $pen.Dispose()
}
$g.Dispose()
$enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
$ps = New-Object System.Drawing.Imaging.EncoderParameters(1)
$ps.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, [long]88)
$canvas.Save($Out, $enc, $ps)
$canvas.Dispose()
Write-Host "ok: $Out ($($d.shapes.Count) shapes, $($byLabel.Count) etiquetas)"
