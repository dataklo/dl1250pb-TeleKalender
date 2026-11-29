from .notifications import process
from .settings import Settings


if __name__ == "__main__":
    process(Settings.load())
