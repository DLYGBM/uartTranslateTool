@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -m pip install pyinstaller
    py -3 -m PyInstaller --noconfirm --clean --windowed --name SerialTransfer ^
        --paths "libs" ^
        --icon "assets\icon.ico" ^
        --add-data "assets;assets" ^
        --collect-all PyQt6 ^
        run.py
) else (
    python -m pip install pyinstaller
    python -m PyInstaller --noconfirm --clean --windowed --name SerialTransfer ^
        --paths "libs" ^
        --icon "assets\icon.ico" ^
        --add-data "assets;assets" ^
        --collect-all PyQt6 ^
        run.py
)
echo.
echo 构建完成。
echo 请运行：dist\SerialTransfer\SerialTransfer.exe
echo 注意：build\SerialTransfer\SerialTransfer.exe 是中间文件，不能运行；
echo       必须保留 dist\SerialTransfer\_internal 整个目录。
echo.
if exist "dist\SerialTransfer\SerialTransfer.exe" start "" explorer "dist\SerialTransfer"
pause
endlocal
