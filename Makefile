# сборка плагина под установленный Hyprland; после обновления Hyprland — пересобрать (make) и перезагрузить
CXXFLAGS = -shared -fPIC -O2 -std=c++2b -g0 $(shell pkg-config --cflags hyprland pixman-1 libdrm xkbcommon)
akari-hand.so: main.cpp
	g++ $(CXXFLAGS) main.cpp -o $@ $(shell pkg-config --libs xkbcommon)
clean:
	rm -f akari-hand.so
