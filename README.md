
# Noisy
[![CircleCI](https://circleci.com/gh/1tayH/noisy/tree/master.svg?style=shield)](https://circleci.com/gh/1tayH/noisy/tree/master)

A simple python script that generates random HTTP/DNS traffic noise in the background while you go about your regular web browsing, to make your web traffic data less valuable for selling and for extra obscurity.

Requires Python 3.11 or later.

## A word of caution

- **The crawler follows external links.** Noisy starts from the `root_urls` in your config file, but it then randomly follows links found on those pages, which may lead to third-party websites. A safe set of starting URLs does **not** guarantee that every subsequently visited URL will be safe, appropriate or legal to access in your jurisdiction. Review and adjust `root_urls` and `blacklisted_urls` to match your own requirements before running Noisy.
- **Synthetic traffic has privacy limitations.** Noisy adds noise to your traffic data, but it does not anonymize you. Your ISP and network observers still see your real traffic, generated requests originate from your IP address, and automated noise may be distinguishable from genuine browsing by timing or behavioral analysis. Noisy is not a substitute for privacy tools such as a VPN or Tor.

## Getting Started

These instructions will get you a copy of the project up and running on your local machine

### Installation

Clone the repository
```
git clone https://github.com/1tayH/noisy.git
```

Navigate into the `noisy` directory
```
cd noisy
```

You can either install the package with `pip`, which also provides the `noisy` command:

```
pip install .
noisy --config config.json
```

**Or** just install the single dependency (`requests`) and run the script directly:

```
pip install -r requirements.txt
python noisy.py --config config.json
```

### Usage

The program can accept a number of command line arguments:
```
$ noisy --help
usage: noisy [-h] [--log LEVEL] --config FILE [--timeout SECONDS]

options:
  -h, --help         show this help message and exit
  --log LEVEL        logging level
  --config FILE      config file
  --timeout SECONDS  for how long the crawler should be running, in seconds
```
only the config file argument is required.

###  Output
```
$ docker run -it noisy --config config.json --log debug
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): wikipedia.org:443
DEBUG:urllib3.connectionpool:https://wikipedia.org:443 "GET / HTTP/1.1" 301 None
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): www.wikipedia.org:443
DEBUG:urllib3.connectionpool:https://www.wikipedia.org:443 "GET / HTTP/1.1" 200 None
DEBUG:root:found 320 links
INFO:root:Visiting https://en.wikipedia.org/wiki/Main_Page
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): en.wikipedia.org:443
DEBUG:urllib3.connectionpool:https://en.wikipedia.org:443 "GET /wiki/Main_Page HTTP/1.1" 200 None
INFO:root:Visiting https://en.wikipedia.org/wiki/Portal:Current_events
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): en.wikipedia.org:443
DEBUG:urllib3.connectionpool:https://en.wikipedia.org:443 "GET /wiki/Portal:Current_events HTTP/1.1" 200 None
DEBUG:root:Hit a dead end, moving to the next root URL
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): www.reddit.com:443
DEBUG:urllib3.connectionpool:https://www.reddit.com:443 "GET / HTTP/1.1" 200 None
DEBUG:root:found 237 links
INFO:root:Visiting https://www.reddit.com/user/Saditon
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): www.reddit.com:443
DEBUG:urllib3.connectionpool:https://www.reddit.com:443 "GET /user/Saditon HTTP/1.1" 200 None
...
```

## Build Using Docker

1. Build the image

`docker build -t noisy .`

**Or** if you'd like to build it for a **Raspberry Pi** (running Raspbian stretch):

`docker build -f Dockerfile.pi -t noisy .`

2. Create the container and run:

`docker run -it noisy --config config.json`

## Development

Linting and formatting are handled by [Ruff](https://docs.astral.sh/ruff/), and the tests use only the standard library (all HTTP requests are mocked):

```
pip install -e ".[dev]"
ruff check .
ruff format --check .
python -m unittest discover -s tests
```

## Some examples

Some edge-cases examples are available on the `examples` folder. You can read more there [examples/README.md](examples/README.md).

## Authors

* **Itay Hury** - *Initial work* - [1tayH](https://github.com/1tayH)

See also the list of [contributors](https://github.com/1tayH/Noisy/contributors) who participated in this project.

## License

This project is licensed under the GNU GPLv3 License - see the [LICENSE.md](LICENSE.md) file for details

## Acknowledgments

This project has been inspired by
* [RandomNoise](http://www.randomnoise.us)
* [web-traffic-generator](https://github.com/ecapuano/web-traffic-generator)
