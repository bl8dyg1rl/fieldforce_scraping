param(
    [Parameter(Mandatory = $true)][string]$Image,
    [Parameter(Mandatory = $true)][string]$Out,
    [int]$Step = 100,
    [double]$X0 = 0, [double]$Y0 = 0, [double]$X1 = 0, [double]$Y1 = 0,
    [double]$Zoom = 1.0
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing

$src = [System.Drawing.Image]::FromFile($Image)
if ($X1 -le 0) { $X1 = $src.Width }
if ($Y1 -le 0) { $Y1 = $src.Height }
$cw = $X1 - $X0; $ch = $Y1 - $Y0
$W = [int]($cw * $Zoom); $H = [int]($ch * $Zoom)
$canvas = New-Object System.Drawing.Bitmap $W, $H
$g = [System.Drawing.Graphics]::FromImage($canvas)
$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$g.DrawImage($src, (New-Object System.Drawing.Rectangle 0, 0, $W, $H), (New-Object System.Drawing.Rectangle ([int]$X0), ([int]$Y0), ([int]$cw), ([int]$ch)), [System.Drawing.GraphicsUnit]::Pixel)
$src.Dispose()

$font = New-Object System.Drawing.Font('Consolas', 11, [System.Drawing.FontStyle]::Bold)
$thin = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(120, 0, 255, 255)), 1
$bold = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 255, 0, 0)), 2
$green = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(200, 0, 255, 0)), 1
$brush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 255, 255, 0))

$x = [Math]::Ceiling($X0 / $Step) * $Step
while ($x -le $X1) {
    $px = ($x - $X0) * $Zoom
    $isBold = ($x % ($Step * 5) -eq 0)
    $g.DrawLine($(if ($isBold) { $bold } else { $thin }), [single]$px, 0, [single]$px, [single]$H)
    $g.DrawString([string]$x, $font, $brush, [single]($px + 2), 2)
    $x += $Step
}
$y = [Math]::Ceiling($Y0 / $Step) * $Step
while ($y -le $Y1) {
    $py = ($y - $Y0) * $Zoom
    $isBold = ($y % ($Step * 5) -eq 0)
    $g.DrawLine($(if ($isBold) { $bold } else { $thin }), 0, [single]$py, [single]$W, [single]$py)
    $g.DrawString([string]$y, $font, $brush, 2, [single]($py + 1))
    $y += $Step
}
$g.Dispose()
$enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
$ps = New-Object System.Drawing.Imaging.EncoderParameters(1)
$ps.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, [long]88)
$canvas.Save($Out, $enc, $ps)
$canvas.Dispose()
Write-Host "ok: $Out (${W}x${H})"
