# Busca la pantalla del proyector y devuelve un punto en su centro (X Y), para que proyector.bat abra ahí la cara.
# Elige la pantalla que esté mas "arriba" en la Configuración de pantalla de Windows (o derecha/izquierda/abajo).
param([string]$donde = "arriba")
Add-Type -AssemblyName System.Windows.Forms
$pantallas = [System.Windows.Forms.Screen]::AllScreens
switch ($donde) {
  "derecha"   { $p = $pantallas | Sort-Object { $_.Bounds.Right } -Descending | Select-Object -First 1 }
  "izquierda" { $p = $pantallas | Sort-Object { $_.Bounds.Left } | Select-Object -First 1 }
  "abajo"     { $p = $pantallas | Sort-Object { $_.Bounds.Bottom } -Descending | Select-Object -First 1 }
  default     { $p = $pantallas | Sort-Object { $_.Bounds.Top } | Select-Object -First 1 }
}
$b = $p.Bounds
# Un punto cerca del centro, con una ventanita de 400x300 que entra entera en esa pantalla
"{0} {1}" -f [int]($b.X + $b.Width / 2 - 200), [int]($b.Y + $b.Height / 2 - 150)
