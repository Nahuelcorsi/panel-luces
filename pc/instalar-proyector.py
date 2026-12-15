"""Hace que el Capsulito se abra solo en el proyector cada vez que prendés la PC.

Doble clic (o: python instalar-proyector.py). Crea el acceso "Capsulito" en Inicio de Windows que abre capsulito.exe
(sin ventanas de consola: la cara sola, a pantalla completa en el proyector) y lo abre ya mismo para probar.
Para cerrarlo: Administrador de tareas (Ctrl + Shift + Esc), buscá "Capsulito" y Finalizar tarea.
Para que no arranque más con Windows: borrá "Capsulito" de la carpeta Inicio (Windows + R, escribí shell:startup).
"""
import os
import subprocess
from pathlib import Path

AQUI = Path(__file__).resolve().parent
INICIO = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"
EXE = AQUI / "capsulito.exe"


def powershell(comando):
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", comando], check=False)


def main():
    viejo = INICIO / "capsulito-proyector.cmd"   # el arranque anterior, que mostraba una consola
    if viejo.exists():
        viejo.unlink()
    # Que Windows no lo trate como "bajado de internet" y no pregunte cada vez
    powershell(f"Unblock-File -LiteralPath '{EXE}'")
    acceso = INICIO / "Capsulito.lnk"
    powershell(
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('%s'); $s.TargetPath = '%s'; $s.Arguments = '--inicio'; "
        "$s.WorkingDirectory = '%s'; $s.Description = 'Capsulito en el proyector'; $s.Save()" % (acceso, EXE, AQUI))
    subprocess.Popen([str(EXE)], cwd=AQUI)
    print("Listo: el Capsulito se va a abrir solo en el proyector cada vez que prendas la PC.")
    print("Para cerrarlo: Ctrl + Shift + Esc, buscá \"Capsulito\" y Finalizar tarea.")
    input("\nApretá Enter para cerrar.")


if __name__ == "__main__":
    main()
