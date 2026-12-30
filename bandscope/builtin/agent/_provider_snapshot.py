"""Filtered tool-capable chat models from https://models.dev/api.json.
Source SHA-256: 05afcea9d71c6ddff27bc4c22c192df548cc3b3a63b6bc09c931a79bc8d9793d

See https://github.com/anomalyco/models.dev/blob/dev/LICENSE
MIT License

Copyright (c) 2025 models.dev

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

# Rows: provider id, label, protocol, base URL, zlib-compressed JSON (base64).
# Model rows: [id, context_window, max_output_tokens, vision, reasoning].
SNAPSHOT = (
    ('deepseek', 'DeepSeek', 'openai-completions', 'https://api.deepseek.com',
     'eNqLjlZKSU0tKE5NzdZNy0kszlDSMTQwsTA1N9MxtjQ2MjTTKSkqTQUTsTpIastMdAuK8jEUpyXmFENVxwIADUYb8g=='),
    ('moonshotai-cn', '月之暗面', 'openai-completions', 'https://api.moonshot.cn/v1',
     'eNqLjlbKzszN1M021jPSTctJLM5Q0jE0MLEwNTeD0yVFpalgIlYHodpQt6AoXzcjMz2juCA1NYUUXcSpxacqFgBCqTVs'),
    ('zhipuai', '智谱', 'openai-completions', 'https://open.bigmodel.cn/api/paas/v4',
     'eNqV0csKwyAQBdB/cT0GnfHVbwlZWEjSgqVgHuTz2wYMJZbGuHDj8V4H65r14cF1pRhIsS6QJIVFGOPUrlsDCRHvgh9uCw9t78OZGydsEc1Q'
     '58OwV1ikJAMUaDX+QTMfp3h97mX+suMsVdk0ZzFdimwJMjNLx4TWuHyEj9k+4kiWVOp3pdGaDEhDTv3K0dzf41Z3cSTUd1TzAmJ1vm0='),
    ('minimax-cn', 'MiniMax', 'anthropic-messages', 'https://api.minimax.cn/anthropic',
     'eNqLjlbyzczL9E2s0PU1UdIxNAADHSMzI0MTE52SotJUMBGrE63kkppaEJyamq3rlpNYnIFQa2xpbGRohqoWYaauR2Z6RnFBamoKftPhOoz1'
     'DNFtMDUyMbKwwKUej7pYAFE1QM0='),
    ('openai', 'OpenAI', 'openai-responses', 'https://api.openai.com/v1',
     'eNqlkcEOgyAQRP+FM2tgK6b/YjyQhlQTqmZd/7/SxmPToeUAlzezM2zfm/uq1DUXiptKNNa74I5jPV/Lo7Kn1zXYE/WkSSTSmGLW8RYlASrK'
     '+1wpOTNVqjxtS67UcL3mp2z8jwouUrFE+EPRFSMcaAeWDk2HdikoNLyAWJuDRKBAqywQiEAtPaZ5MrZ130DMDczGwER+m33ihicufUa7'),
    ('anthropic', 'Anthropic', 'anthropic-messages', 'https://api.anthropic.com',
     'eNqV0kEKgCAQQNG7tHZAB8e6S7SwMoqiovL+WUG7aMaFbp7yRcsyayYf2wD7Ms/hAAKXKaPvoQwW13JsMdxTpV6+rHFn487XU0gaWbr3wxiT'
     'JpZ+u0nSTaJuIzhaFC2p4DdYKCQ4lyRbyf/g4ufF7XVHfLCzvxZQI6XDzeem6gQ14NS1'),
    ('302ai', '302.AI', 'openai-completions', 'https://api.302.ai/v1',
     'eNqVWNvSmjAQfhevXYcEAvgCvfuf4J9e4G9URgTLwfbxmyOEGJLY6dSb3c1mv0OWfn/vzpQ+B0rv8MoOCC5NNdwAYZTt9igRf/ZpmfGfsZ+o'
     '+Of3/nt3fY6QH1KohrGveCgRoQiXb6FfdVt/Vf/gyyiJc3ZCZpVsHkAORhBKUVJg17k45lwdOnSNP/DPX9pm8Kj+BfoT9RCMtA8dfa8fNdxT'
     'FvzsO7jV19vwpPTMk7KSFPn8u50ViJ2HysN/cdCW5gnOcFlazdMHy4AMqv7atUvxnJDUKv3TVNOZwq2q7xMQIAYgm1NG4SmrskPXtnQM11Xh'
     '3XMaIpuAZmpjKBFu9dp3d8gOxW5P1ETlzxtr0kMJ3YPN9bJGwMXcWWdW7Ka6ojguYeV9zGVDwF6qU0PZTJF/pvp+EVeTyk0/CH0LulTN4LhW'
     'EXEthVYehdZK5a4GV7z7hKLjrW7vdXsNMFXfjCirbeqR+q+nM/KIWSgLCZgHpxc5SMFor/GLhkdH+J4ODSvM6CC65IetRoRL5hAvcyzfCsAr'
     '6I0D9JYoYcbun+7M0FevjevRWWs2RrEFPJtp8JN8eT0WprheDZPhGZRxxzOJAU5wDgn7WwZGYSTFeoJWjim4sHpIjJPoYBQrTtl+bjufq7ag'
     'JonZGzD3Mg8n9KEpOUGVnubYbW80/DZNvD6WQRHpZFZWjC7Yi8OIURDs40Ju8dd1K17tBePUnzq7pJvnmD/mmOG4yS4BD9sCWcZunyUBi8mg'
     'rdrOH8ibdPdoHS0xwgmc6FhBkiZH6GnFDEdggLeBU71ErggmqZk30ldN//rlIMqn8HOrRmiqkQ7jTh+Bcra3yHBxmwU/EsXLpSm+Icd0s/bh'
     'jO1HH/F0yYtxMRImocEtEuAWZ4KfA1r4xCv8czedqg7YFnkGBCVgwj7UeAoWK2S+LJIzJkaXKNxlJmXi4arCTVHJwO1tTnMLkkY4QlU4RLV1'
     'r/lrp7tMcZFbbxdvlC/QDaDsJEa1VDQ6mNt8qOiGfSHRiPjluzk9LKElOuqZuSNN1q6qrwe9dlfCH1SCUIK0H5hgr42EMePCvhxiLUQDasnw'
     '7ZAFTmlXzk4szFE0njLcSxElEWN+a6Ws57fw/k3uFjqrz91MCnVrwnashCUJwMIvJ5dRdT1cYOdzIT5ifPKzvUw2kBzxMaJrR5Y5zO3+JUXw'
     '6pNFcwXYY8WrBSzALvFRtrBkvVYSkcMWGkxK5mYqwcJUKUHooO3agBacaXHy0aRMjglZ5OMi5uIGKxPP4VUPNWuRAVIKLye5OAs72hMUIcz1'
     '5KW3hGSgGrLccER4I1pbFZLkKhPyTq4URyf7ctQcZvM/lmmSuXZJ8XnVA3vz+ELCtpK6ZR4//YzWamIhJHOxWGMwXrI4RsVsY85UG1w9ApFq'
     'wIvyoMyiFaU+cz9QX9uJvvxZs4OikIPKeaWJ2vo8L6E1WetJsIK7dCYBStzLL/8fa8lPtjgWfHE0FoHVYyQerIggtdcHI7vtTfj3f9kwvTY='),
    ('fiftyx', '50X', 'openai-completions', 'https://api.ai.50x.energy/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwEz1DXbecxOIMXUMDQ3MlHUMDEwtTczM4XVJUmgomYmMB1RsUXA=='),
    ('abacus', 'Abacus', 'openai-completions', 'https://routellm.abacus.ai/v1',
     'eNqVV+9vmzAQ/V/yOUcw5ke+bpo2VV2mTZX2peoHJ3GJhY1TDG3Wv35HIAkkxJhITYn0OO7evXc+np9nmVACMuoF8CqZ2c3mxA+XURLPCSV+'
     'EszLouLHr5f582wjWbXlYHSe8xIiiGv48TMnwbL+NwTX+8qMg1OuRC5gx6Wo1CWNOIpo3EduOd8bzjNgYvENr5/q67+hR+B7XQKQgISXZ9Fl'
     'ePusfQmxR4GZsmD2tFaY1Iodvjws2itYdYIHMT4r7N9RGY8p9qlzjxepBuL5N6S+MmkuN3wyAbpIFz9+riDyOtGHWtDSFELOdW6lqSkycCny'
     'BDVa2oFvHzwPQbGDnYJzkrt/20KnfCTRE3rDivVIUaoyHLha82KQ2CH5vbK15Ki/wF5auRN5JvJUsQ1ecbN4yDOJvyGAJ8UkEtOkQ4MkXg7R'
     'R6DkxRjTSuvc7HSJ0n2snfdI8b7fhbZXMiBCepK7XS6jXvFJYvcKl7oQLAfJ1maRSqEwXsN923mrShlawKGjHzrfTmjpjomswpZGLrIm47K+'
     'nmvRlLkWocJMOekOh7RBVrmLa8eLU0JpeA+8GPZjOksLnUHooSKiVhC3YmdrtqkMygldUaXXGmwV1B9wTaIuc6iRDfWW16fRPeGYPSsy1A2d'
     'NAqIPY0/OOUW9VedSOOTX/xQ2p3Wn+LUxZy95wTJV6ulruLfRL6i/MRk4sDknSFRzyXwl4SOtbdRTWxTTa9Zgb1Zby0jx2PGwsi9tJuO+Qkl'
     'I4n3XOmozKjhE6QoucupRtF3Dlq+ORZGjIqOijCyw4lzgo7OiRPQYfA0DY9sDb8aqZeAcXhvOrbunLyPUbvLul0OYTmtz24tJs6iOHIcTdwR'
     'gtpbrREG162mH12f+tYjKIRkhAatU8kXWKBiiKZkDaI853BnBcLdFWpCZvNwTGW4vrJcuwDtmEsD8GzDP/4u+Ie1A31dht23kji8kwSFjd7y'
     'gzWVPr1u7zq0lY1L3k0mwYQccOP1g4jghoeNG6mQuMRttq5zYN8eWO95jgqu42tj8KXMX89O0UmM83hgSaj30kZByERSM9GR2hHeQTqA9Cla'
     '97FDOCuk0FXJQUp1RnXKPaOUqPcbCTeDY8ixF3Djg7vYl//b6I4S'),
    ('abliteratedllm', 'AbliteratedLLM', 'openai-completions', 'https://api.abliteratedllm.dev/v1',
     'eNqdks0OgjAQhN+FM0vaUkSfhXhYdNGGFrAt/ry9aEAlQTBedi7f7Mw2zbKgVEZBGUccGlsHIWdynaSrl3rb0nNswyzYEzWOqISz7PhCozsC'
     'Zzz90wat9hYLdP5jQcxZKsZ+0zoC16AtoW6oWkgjk5MF/ken2qqDqlAvWA/aQBLFvQlzrTxZ9LSfv2Jk+zFid3vcMhdRoHYTGeM37XWSXcJO'
     'F6riaA0ikh5wk+RBKFaCSznIqPhAG7zOcv2v+1J0Cl2gjKpUFwqmAxMuGGODvLHtHb+v2/Y='),
    ('abliteration-ai', 'abliteration.ai', 'openai-completions', 'https://api.abliteration.ai/v1',
     'eNqLjlZKLMpJzdM1VNIxNDCxMDU3g9MlRaWpYCJWB6gqKSezJLUosSQ1RTc3PyU1RzcnsSg9VTctJ7E4Q7fMCKHdyMzI0MSEBN3kaYVYCQY6'
     'liBgoJOWmFOMR6MSzHwQZYxsTSwAjGpS6Q=='),
    ('above', 'above.dev', 'openai-completions', 'https://api.above.dev/v1',
     'eNqVjssOgjAQRf+FdaehD9r+C2HRhKkaW0FawM83Eg1UDcZZzGzOvXPqugin0MHEqQLnbTwWhJXSVFoRJlipOUnDiMtqyBbuhw5GnwYbe8T2'
     'j9Q+2iL2EfEMk6RsNVqGCCMfJwscfICKinf0R/dLJOt11seVvs54EdRAsLcNybUy3wQ4OBvTx/+88onuUc0dM7R0yQ=='),
    ('adaption', 'Adaption', 'openai-completions', 'https://api.prod.adaptionlabs.ai/api/v1',
     'eNqFz00OgjAQBeC7dN0h7fy1noWwKLGoEYwK6vUVkajExM2svrz3pizNpu1ACoKmTf3WWO84SlDrybuAdjhf8vNUtjSnWz5QEQFDbSwqeuaf'
     'bp3zsc95D1dexlJk55xtUtu//TQBZyVz6ELlrkvAQL6G3fAYIDpGEQaN3/2zRK0h8T89fSVAq/GtV7WKkH646g5mSFTB'),
    ('adzuki', 'Adzuki AI', 'openai-completions', 'https://adzukiai.com/v1',
     'eNqFkUsSgyAQRO/C2qHkp9zFckFKTChBjb/k+FErGlGTsGA23c28JklQYZyBgmECdVOhgIRcijhaZ9f0er7SIEGZ1nWrdQEDH/W5Ve1tcswn'
     'YJJPwzNcrQOB2V5KGAljeio9iHJl24/q/tAlwxKcev6Oe2P9A6r6i6pgZMqA7iugESWc+wZnSjO+DW6TLCinUn5tagn1WvKpnHEVDBSLzbon'
     'TKts91VnRflkIVjTabQgHcLTFxDFlkc='),
    ('agentrouter', 'AgentRouter', 'openai-completions', 'https://agentrouter.org/v1',
     'eNqLjlZKz8nVNdUzVtIxNAADHUNjQwNzI520xJziVJ2SotLUWJ1opZTU1ILi1NRs3TIT3bScxOIMhHpjCxMQhaQ+FgAlwxkt'),
    ('agnes', 'Agnes AI', 'openai-completions', 'https://apihub.agnes-ai.com/v1',
     'eNqLjlZKTM9LLdY11jPQTctJLM5Q0jE1NDIwMNAxMzU1NtMpKSpNBROxOjClRnqmugVF+bqJOQUZiUo6hgZggF89fqNjAYYfJ+Q='),
    ('aipg', 'AI Power Grid', 'openai-completions', 'https://api.aipowergrid.io/v1',
     'eNqLjlYqLE/NM7bQTctJLM7QzUutKNHNK0srMFHSMTEAAh1jI3MzC52SotJUMBGrE62UXlCim19crGtoZJCEqiwtMacYqi4WABfxG9s='),
    ('aistupidlevel', 'AI Stupid Level', 'openai-completions', 'https://aistupidlevel.info/v1',
     'eNqLjlZKLC3J1y1LzClN1S1KTSzOz8vMS1fSMTIzMjQx0TEzMTAw0ElLzClOhZCxOig6SvLzc0hRn5yfQpzytMTiktTiEt3C0sSczJJKYi0g'
     'Qh3xTk4COoAIZSSEGhGmEQyhWABvzoev'),
    ('aiand', 'ai&', 'openai-completions', 'https://api.aiand.com/v1',
     'eNqFkstugzAQRf+FtQc/eeRbUBaOOjgIjIlNWilfX9OiUJe0bGa8uHdmzpWbJntDnAJiD7qjz/e7yjm0gw5X4IKrjHCm6qIqiTxJwUsy+zt+'
     'lTNpMm31w43QWk/RG7eJueSsEqTVQ9jUD92B84aawUKRq506GW2dG8PVzfG2vrMd9DLeNfmfO9ae2A6ZGK/+Z7I4a2rvASFM2vfgJhw3x0nJ'
     'itepI+WS35tWS8Fe0t0+cKRLkXkNorpkRJQxbfVS/Gv+Qcp/JLBkB6zmckef2ve5HyRunDMDUoPWalAg+QW6+cmztsSxJBrHm2kGF0L8Zizy'
     'ryx7pPMnR6jNZw=='),
    ('ai-router', 'AI-ROUTER', 'openai-completions', 'https://api.ai-router.dev/v1',
     'eNqLjlZKLyjRNdUz0y1JLSpKVNIxNDA1AAIdQyMLEFVSVJoKJmJ1EEqL83OIU5hTmkeUkabEKDLBoygWAAO+N78='),
    ('aimlapi', 'AI/ML API', 'openai-completions', 'https://api.aimlapi.com/v1',
     'eNqlWMmyozgQ/Jd3dhkkxOLr3CZijn3r6IOMZZswSAyL29NfPyXALEIs7n6Hhx1RKdWSlVX4+/evixB5KcTDeX+AJ4Nrysv714G4zd/Bi5h+'
     'XHlaikNV1OLHwQaM77zaAKlcSJ44t7yC4EigEkXBNcRvIIRG+qGNewSX1b1QeRI7ccrri4A7Tx41+Ed/uMqGM24qVfrhPaWSUlTbF+WiiEVe'
     'FUo6w0fIHkQDvSAK2CEiJ2rcliZnfubOvz+F9I4RZPwFeZFkYnSXR9yQLgcFaS03cjcx/zwDKq/L7fhL/uCSO9f6Vusw9hvXaVVweNJ1hI2f'
     'WM+eoSzyw+BNtuXoeVltMe2m1C0Vzk1kiUzaCyDllSir4Z7A971gDaaLafi2jYE9mExU3MnqEpmZ8+IB5OgN9jayzOp55edUYEHJesZNbhpi'
     'YLvqF+hEpxke7pmh2OyXRQeeSZlg/4hXvl5d00sanr8ONKCEMbuL9ySv3z7qoykbRTNVKbOk4Y7yWEPKCwVuRLxZKNP7ZrEcWQX85A8R+ZTR'
     'k4EaCHFLkywTBXguIrqIbDmo87LiN+GgFPBCO8e+mpOjyJ6HOeXoBuXmsrZOnOqeyEcibxmP8ZMoHfya4ncoM56mvXddFvbI1Tq3zcoGexpP'
     'KVneVeU8kiyBx7jruueukDZgI7Xyj6246wrtFngN2jFODcTmULC49ekFvxfGNmpxYq9TYCwEdMbOaQPMxtWGci4o7oeohsjsGK3DskSPtBTz'
     '1n2CTFySOsNx4ve6YWucJaXav7rhTvBZUdsU+B+nINxIwUyfyLo+De2fcWDgkTMkON2pHzRXBBj4KoAGZ+CsA3Wzxkaxfhw+oaqLM2aKujT0'
     '6dZS5x8ZaGX6OjB3X7cwkFyqVfs5URpxxWBcbyBKm4KFMPooJvN1yo9CPDja6weIy01vsk0+R1ltANr21ZxcqIfOqQuu555A4tQvBMcmbsSS'
     'vut+Op16z/oDJuRiH6gL2yauOSPIexdMKoFo8UzEz4GXOzZC0uwBf4yEuC4rlVVKpWVL89C3DqwlYWTH4J3XQzDfqM7/VeLCZYz2Qlwc/Q83'
     'Ebcj5MpqtQTUCVsFTirjQawu4rVK5Z6RbNjJ3p3V0GxZsoDubyrakmSfI8Gz37k8GgbR1LAQKY+F0z4wP7yI74PgtCe3TvfcHver7DqWoOhQ'
     'n9ChX91TSHyjK2xI7w1874WNPO4ARntuXBJuf41ok1yTtuztqrizQED2mqqyhJJfxa3mBZJytB+3fWPs4fbfGjbCWW63VdhYA6/4evqZAE42'
     'bZDiVUHk4nDCcicSC1jH+q2VnvA1Z9Ia/QEjBvvI4DYdlgloJJP0OdSukfAUrDSdBmzaD9zTRGi5R3036ruk+fVksUee6jWeaU2fuLg3eLTZ'
     'ZOhGg40HooeNrw8YJzAyFgPbBNK/R7Qi2S9QgxAsABoBD5s3Qout/bc1eHo4Kikb/KLMEl6s7qIQmE3cWeQFeJ/I7mGYT1YcDwvcrjddyU7B'
     'nHsGAt+8W0TnVFvkVQib3GHLgBFEgXcQrI47it4Wu94IIU15xp1/9H+sqQeh+xf83dUUvrWbTJ/B0HIKAn8p6Uj1bF5D4Inl8trKoiLOWnFk'
     '3ewI+82zJO6O7/xp7A1vxsRRTQqAEHyu0tPMH7jRdvZmoDxFNd+DtPiIMDdY9XHeh1JkyoCsXtR13b4uffuF48PbD1q1HKtwO8FawbFJ1sRW'
     'J3aQRXN1+fE/twYyDQ=='),
    ('aigrow', 'AIGROW', 'openai-completions', 'https://aigrow.gg/v1',
     'eNqNkstyhCAQRf/FNW3JU/MtU7MgmY5SghrUPP4+oLGiMybKgt6cas7t5nJJSnSmMVChNaNLCM1EIXNFlJRckcGPOF1XEshuAJVy0P3gdSRl'
     'Fg6hrIhlg8aWTn+CE5GbDmFSPXCldSDTFUQ5zXJ2B82GAhpsmxOG7Izhgvat/R98+8BGQAizSqIYFeIPyerr5tsSD0QX+kX753UoznJV7JlS'
     'GNAfhaqNM1DzAHe+/W261H0F7cuTBoezmkCwY3M0fN/WINI8IXKe6E/ZQDfErkes4V2Et1+t7quV5RNndG/7p3Y/R+dpcd92Z1Vx/5Hc/ICH'
     'b3r9BsGp8/g='),
    ('ainetcafe', 'ainetcafe', 'openai-completions', 'https://microquickjs.com/v1',
     'eNqLjlbyzszN1PU2VtIxMjMyNDHRMTYyN7PQKSkqTQUTsbEAsgsKVw=='),
    ('aixy', 'Aixy', 'openai-completions', 'https://api.aixy-gateway.com/v1',
     'eNqVkMkOgyAURf/FNVQZtd9iXEB9KikORTv9fVNNE7FVUxbwNodz70vTQFmjlVbh5Q4Nx0xorJgOEInGg6ikhHM0uCuMV4bSoITaNCacHsxx'
     'A23zJngiYomkEEz6gO+o1eO//6tn7toSth1L6KScnsdiNJaJj+QAXQ9wDj8DLqzqqxlzZJRsetghWUI7/T1i2gFhJIrpXrYbx51rv8IVyvbr'
     'Jm/XvzzLOmIKh60ZYL1T9gIWm69u'),
    ('aki-io', 'AKI.IO', 'openai-completions', 'https://aki.io/openai/v1',
     'eNp9z00OgjAQBeC7sO6QzvSXsxAWbSxIaEVp1esr0RhDCKvZfHlvXttWpxCuOYQJHrJG6KPLZ0COBkpUFUMurTKaWWyIs97FHFhZ7qFjbTXN'
     'cfTLCPihpAml3JV7HUqRP84fYlK1AKPkGyqSZO2uuz3DRdQWyPjfFyiQG9oGhpScBNKrU5pzzgQZbTcsjbksLkpAbPzhruFaYM4ZkPi6hewa'
     '+T1/snsBBptnUQ=='),
    ('alibaba', 'Alibaba', 'openai-completions', 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1',
     'eNqdVMtugzAQ/BfObMA24PQL2kqt1EsvRTmYxEksbEh5pZ9fCqSJgwG3SIbLzLA7O+s4dnacn0rOU2iCFYK9ZOUREEaB4yK/e1zyQDCK3Kqo'
     'effauLHzeeZZACRMgJHkCsVRywx06EEqCFedXrAOaeQignyKTXqKfc1rpUIJSElb6KnIbxSH7zS2PULxBYYS2U6yxFNsy4o8gwa15IZnlRgV'
     'v2eytCFCLauCzfduZG/zncgOE3+3rPri57+4usETIyOrNeQqE31urrObw1tA+8iQ69A0qO79x9Pz27v3+PL6w1jAXkrQcmYq4GYphpXwKUGj'
     'lVhKAVRMSueS5CgMyT1nCKlFlD07aN8itXcZ/8FfbOUvhZOsS5swUOMkTJrRfUO9mQbNCDBN7jw3wn4vr2Wo3s8kMNR2YSzbNTaC9+Iz6GFO'
     'sGdl1a4EbwQ/z5m2+QaNWrWy'),
    ('alibaba-cn', 'Alibaba (China)', 'openai-completions', 'https://dashscope.aliyuncs.com/compatible-mode/v1',
     'eNqVVsmOozAQ/Zc+pwDbGNw/MIvUkeYy0mhafXASk1hhGyDL5w9gEjAYQyJ1fHmvlveqKv35+XYQIi+FOMPVdxBEMS9PbxvktZ8NeScYBZuq'
     'uIj262tjJADCyLezrjzdn2Tq2tg+o2FgZP+7idQHQnfAya5PhIOa6evQrUzllt/d7oXtILQJX1Yijy6p27xAe2xAKRlVwdPqII+y4rEby/QI'
     'xMHAZWGPf4wToM6gCESQF2Id9PfHz1+/3e8f22WokiLhd7sMZ5lIOJNa47zIBhG7dx5b/8lErGC4Ou0kj6cyF+LwMnWBMDG0oX3T55RiHzM2'
     '69aHcmsw3ppfEY/LnneXPKtLTGSSwRU7QdvdJa4KPm5vwUiiqvyz7CdxGGRJKsfrZ8JbFml5h5pEK3IYurA3oYac9LOjxdb17bALKK2ESXId'
     'a5CkNc1jiEw00akPUbR9MnU4jK2ulhcSNLh5zG8ePXo35i9sxAJUlRuu8VDJjBdkfgTM40tpjzddw75W0/ppd3VQc7dzppv1KMZkhqnsYKyD'
     '4WaPZmLBsJlJWjVEAeBw9+zPUIqyuL4oTxAK6ipMGgT9b918POVwPYPYw6FP7UrpBhuiKSDV7tA0dxt8AlfBLejJ8GAnbOr22ZzDBgayM0oZ'
     'y32WRnF2G/hH2hVodH50vY6FoBJFItNWtRfpBQKPYvYkEhwGbF1e8Aj2n8TuUUxNemg4UIhS8GI//IdtkGpEyPZQXYpdM8xKPobe8RjaXQ2I'
     'eFnVky+uUtxsu/j1HzsDByU='),
    ('alibaba-coding-plan', 'Alibaba Coding Plan', 'openai-completions', 'https://coding-intl.dashscope.aliyuncs.com/v1',
     'eNqLjlYqLE/NM9Yz1y3IKS1W0jE0AAMdQ2NDA3MjnZKi0lQwEasDU2mGptLM1NTYDElhLAAGZxid'),
    ('alibaba-coding-plan-cn', 'Alibaba Coding Plan (China)', 'openai-completions', 'https://coding.dashscope.aliyuncs.com/v1',
     'eNqLjlYqLE/NM9Yz1y3IKS1W0jE0AAMdQ2NDA3MjnZKi0lQwEasDU2mGptLM1NTYDElhLAAGZxid'),
    ('alibaba-token-plan', 'Alibaba Token Plan', 'openai-completions', 'https://token-plan.maas.qwencloudapi.com/compatible-mode/v1',
     'eNqFks2SgjAQhN+Fc4bKzOTvXSwPqNG1gJWVdfXxRZBVcDQ5JJeer7p7slhkmxibNsYS/kyOsK2K9itTqPujOJjb83s8xf5aKnEAkNB8nvo5'
     'x28DbFdQ8OohJddNmql0V9Vg855ngvVOIaP2JPHq4vKZVe7rPZTcGW2Ohyfi/U0H0+jTwTgP8+Ykz0MwfhFti6oVbdxMgw7ILxamI6OHSR2S'
     'g2f2EFB7xgR9sE0J20PTlHtYHzYxG7eBrmNKjXloqlP7gDpr2clCKZZUgJsvQWDO2k1EH0O5/zzvP2xXI2nylhRSeLcjl0i9vAJ5lATo'),
    ('alibaba-token-plan-cn', 'Alibaba Token Plan (China)', 'openai-completions', 'https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1',
     'eNqFks2SgjAQhN+Fc4bKzOTvXSwPqNG1gJWVdfXxRZBVcDQ5JJeer7p7slhkmxibNsYS/kyOsK2K9itTqPujOJjb83s8xf5aKnEAkNB8nvo5'
     'x28DbFdQ8OohJddNmql0V9Vg855ngvVOIaP2JPHq4vKZVe7rPZTcGW2Ohyfi/U0H0+jTwTgP8+Ykz0MwfhFti6oVbdxMgw7ILxamI6OHSR2S'
     'g2f2EFB7xgR9sE0J20PTlHtYHzYxG7eBrmNKjXloqlP7gDpr2clCKZZUgJsvQWDO2k1EH0O5/zzvP2xXI2nylhRSeLcjl0i9vAJ5lATo'),
    ('ambient', 'Ambient', 'openai-completions', 'https://api.ambient.xyz/v1',
     'eNqFT8lOxDAM/Zec7cm+8C1VDwl4SkTSGSZl+XxKSytVaOBiW/Jbu47FmjKNEy/xNhADKUyw3oEORggB51gawXR7ox469kR0bUQvfDvw3Zwk'
     'nktszyiF9P/wXz9o5N9DnwIqnxho5V2AIB/UAtqRNY+5xk/+s7HqWVpL4dW27iq7X8pH6Fa41VgKA+WUNAactdodMxw0tU0YdfoLP1wuQyE+'
     'UK0RDSo3M0zCPO2kNdMdE9RiscA8tvn7OKGywu+1V+5aZZl9/wXhAoZ4'),
    ('amd', 'AMD Token Factory (China)', 'openai-completions', 'https://developer.amd.com.cn/radeon/api/v1',
     'eNqFkTsPgjAURv8Lc2/T9vbBKhofiRiNhoU4MJRIxEcUo/57RVCsQV3a5fTk5Gsce7Oz3UpAFUAHA49wJn1lNBFacClJcTjZx7EksTe8Skjz'
     '5LiqMBSMaKVQu1TP2v3c2jVEknLoN3ypRV8yxtwHYbbNutMQIpDUNCV1QVuI+4L/g8MdRILqzxaOnBnRalYgyi0qoL7SJD82YDkbUr9ywsRe'
     'ildEm3cwDkFRfCa4ZLtZmOCn8m3nLyu73oHdbBK4fzUPYLR4qVEY7b+ZlzdPC5Q9'),
    ('amd-tokenlab', 'AMD Token Lab (Global)', 'openai-completions', 'https://api.tokenlab.amd.com/v1',
     'eNp9kL0OwjAMhN+lc1zlx02yUhCIoRII1CXqkMGIirZCFMTrQ1BR1CH1YC93Z392Lju+aUBQRQkrVWZMcLSF0UxqKRDZ8/GiX2uYyzZE9xPR'
     'DWrMBWw7P16jQVnknM8NVTu060MFNWBu4o4pW0mj7ZJBBC0PtaAtQIazleBG/sfFd2MUBkKVW5Am7p6EKbwE3Dx3R33v4fs7UcL+nMRqPlrB'
     'YrY='),
    ('anonrouter', 'AnonRouter', 'openai-completions', 'https://api.anonrouter.ai/v1',
     'eNqLjlZKz89Pz0nVT0/NzU3UNdY1NErSzSxR0jE0NjQwN9IxNDO2MNEpKSpN1UlLzClOjdXB0GFkTlBHSmpqQXFqarY+jKFbZqwEUWkA1QBW'
     'C9URCwCTiy4a'),
    ('anyapi', 'AnyAPI', 'openai-completions', 'https://api.anyapi.ai/v1',
     'eNqVlN2WgiAUhd+la9HkT9+l1QXLTsoKhYXYzOMPqDWVSemFcLE/z2GfjYfD7gRgeoBLdtugK0VnJfpml+T78UlIScNyFqqHxNkBjskKaKz+'
     'gP0KmdVWXxBNyYN0fAfNXSg611htZJVVSgwnQNoMPaKo+KdyXC4wbaALJYxDLKVBy1a1ixK97jpwvgiPF1nr7QNWa10ryGpoZScRmWz2nsFV'
     'wk9AackKnnDGCI+cCu8Sul6klb2zQnn1vENK2BoQZrkHMcc5pbdlBMf5vJ+ozTeHoGqEW4HuhV598KnZ7kIedWExoUbIy+BHxLwHE8bphkBE'
     'sce+ol09ClE4fFT9bBNO2RwYJR1EfVoBNzLzXf40DU3nk8z+TKN/LyXfqII7NM3nr/oGitAAwQUvXwL7DHyl1eRtt8+prnQDFrJKt63oTsgi'
     'o/z13pcI73H4pUyzWiT7+Ae9QJ55'),
    ('apiko', 'APIKO', 'openai-completions', 'https://api.apiko.app/v1',
     'eNqLjlZKzkksTUnVLc7Py0st0TXVNVXSMTQAAx1jIxBZUlSaCiZideCq8wtKiwmqTUlNLShOTc3WLTPRLSjKR1eblphTDFUcCwDJUihp'),
    ('arcee', 'Arcee', 'openai-completions', 'https://api.arcee.ai/api/v1',
     'eNqN0MEOwiAMBuB34UwHFSZ7F7IDiWwjgCywefDpFRNNdAmxl7+Hfk1arUlM6VqWtBnHvIsOvOgQ1pwIRS6HXp0/OZlQLN3ybkeqycXatVjr'
     '2buBm3zKKZiyAHJUdcGrqBhkjSr/4m15Nw5SntkcIvSd+CUokKtTkxyGvy87fqT5i/EBOfRiPg=='),
    ('liquid', 'Architect Inference', 'openai-completions', 'https://router.inference.ai.exchange/v1',
     'eNqNkksOgyAURffCGAg/xb2YDqhFJUq1gnb7JZXGGhvpBCbn3XdyoSzBTevRad2hRWCK6l65FlFGBYCUiCKTOeSFIIRAP836fVxgCTpjDep4'
     'mBinYUM/945VU9UaryuP1exT8E8dQuW5jjV2QAvD+TrxtYNTIllyxXl601uUYf5PdkQPUK16t1GPp75zXCAmrwCyPLQtUqaxCiI5Pcjuw+PT'
     'JHpeRVlCtBk9GpwLH4IE04gcycsLcgin3Q=='),
    ('augure', 'Augure', 'openai-completions', 'https://api.augureai.ca/v1',
     'eNp1z0EOwiAQBdC7sJ4xAgPFszRdkDjUJghaaPT4iiZajW7+6v2fmb4XNYcpZdQClFWSCKTVjqDOC0PwsfAAvcilTGmsOaF5Oa06656uRWNz'
     'Lrz3kVEKkFtyprO/2HuNmvy/l0+c8Hy5h944DNGXAya+1q/O48zP0hiPaFZP0U4atYbDDeDrSww='),
    ('auriko', 'Auriko', 'openai-completions', 'https://api.auriko.ai/v1',
     'eNqFktuugyAQRf/FZ8bIVf+l6YOpUyWCcqS2/fxCb2rrsSQwL2v27Oxht0sqROcRWzgLOJrSNwmh2f0QXohYjqXxSE7DiHuy5N3Q/6BbbTW0'
     'LFUJYYpRIV4lAm+qHvoWRMpnYvd3AR1MOVYIvRs9CMgnlrLiC66NBZnSMDVjuWSEcprl7MPc3wU74KkCZ0Y/6SkpuVrKWd1pW17BsjiYZaKI'
     'c9c05yQ0um68Q6y2e2qMXcEJjYmGi2eNl2hIFDJXa4aeYfi+6/AU4lDbcSyz+wG/dia3d/YwHbDp2/xrdwY//8w6ur8BhGG/jQ=='),
    ('bailing', 'Bailing', 'openai-completions', 'https://api.ant-ling.com/v1',
     'eNqLjlbyycxL1zXWM9JNy0kszlDSMTQAAx1jI3MzC52SotJUMBGrA1dqiF1pWmJOMYZaA4ha3TAfJR0jMyNDExM8BhvolmTmVQLNNTY0MDci'
     'wlg0M5GUxgIAfPM+pQ=='),
    ('baseten', 'Baseten', 'openai-completions', 'https://inference.baseten.co/v1',
     'eNqdUstugzAQ/BfOLNjGBK5BUaooaVQpEpcoB7dsEisYI9vpoV9f6EMl0FLaix/SzuzszO73XoFYW8QLCBkumveufec8oLAshT0DZZR7PiU8'
     'jZOZz2bNl/vOXPHtOPjTGGAprBuneREStDmFd5t7iINOTxpRkrDbYqV1Zc/aNS3XUklYR027B6PHUb8qJTSZoHQKzThD9SwLKcJtvlqs5rBF'
     'pZ3RFURBDLtrjQbyTWMbyWBOWdaZ6eO+tQKdAKULLG2orhbB1sJcQNdYjbth8Fjik5O6CjMUCmhABoCjKO1PEUXv435hYsZZmo6lGvXc/U5W'
     'D/GvRNtVAJLSDjpKOSGkN9Bwjf6ijY0Xtwk0xKfagba2zfPR+ywc2nt4BWkuDDc='),
    ('bee', 'Bee by HEOSSI', 'openai-completions', 'https://api.bee.heossi.com/bee',
     'eNqFyksKgCAQANC7uJ6gGU3tLNIia6LAEOyz8PQRUQQt2rzVc0545qLjEASgxNIQWKwJ1rQxDG1YuIHrjNPOAkgTKgWSjLZXOrmPTzH2T0It'
     'rfqmLs7+7/gt5+eQqox+neYAJDs2Bw=='),
    ('berget', 'Berget.AI', 'openai-completions', 'https://api.berget.ai/v1',
     'eNptTs0KgzAYe5eev0/tj7W7etgYThjsKB7KcLXQWmjrZU8/mV4GuyQhJCHDQHwIS5pD1rbsrLfY8YLiPQYCnDVSVTtBjuv0hREG8tYWQzTl'
     '5dZjXXA8O51mArQSqm7kv4YJwbipNJP3GgVy2qLNBJhkVAhQ9MR+896mHLXbTvW7wofXziEvGDLR4nXZ3PWZkdWVPK4ClVwJeGmXjqHxA+X/'
     'RBQ='),
    ('blueclaw', 'Blue Claw', 'openai-completions', 'https://openai.blueclaw.network/v1',
     'eNqLjlYKLE/NM9az0DUyd1LSMTQ2NDA3glFpiTnFqTolRaWpsbEA6LoLmA=='),
    ('bothub', 'Bothub', 'openai-completions', 'https://openai.bothub.ru/v1',
     'eNqFkMuOwjAMRf+l63gU59EEfqVikc64gEiaKg++H1pGoryEF/bmHPnaXdeEmgny5NIJ8EfCbxxLOva1xNQw5Mpq07KNkgYtK6nS0nasa/Y+'
     'gL4Kg3f5MKNLMZTIjXiLvkCD8/lO/RFNmegEZwVTisAtrhRp1Tw+K0sO4EbiF2k/lWuaFnwd3YzqWyRh5/GQe6QQS4ojSKi+JAda8x6c1v12'
     'SESre27y0x4KwYECiT0cy78hWoFKMSlMu/7n7gKPgXLp'),
    ('boundless', 'Boundless', 'openai-completions', 'https://api.inference.boundless.network/v1',
     'eNqNkclywyAQRP9FZ0YlVvMvKh9wjByV2CKE4s+35RBrS9nhwFwePd1NXRe2tR5GUgpojIqfBcIVk/wgEKa4OhA09Ek/riOqiw+j0lmDDykC'
     'L/kEPw7CRE5jBV/CAAJMcmri+BsuevMam42G3r+2edY6RK07GFmJt7moZDvtnKtRJ6PvwXCBiCCYsV8jjTJxpr++taOlnIVzB384uRh716P/'
     '6TajO2i9exFt6gEqieku2+ZJHNkbpGttC91yd56bH3CtVVewC5ATRqRccz/9iGeJgnO6kXLa+qH3jkJMQfdPNI+Fu+MNL8PDPQ=='),
    ('bumo', 'Bumo Router', 'openai-completions', 'https://router.bumo.ai/v1',
     'eNqNk8sOwiAQRf+la6aRFrD/0nSB7aiNWBoe6ucrti40KkMCbE7ImXtD2xa90XFAOOrxFEGCLBjfPBfjVZOu4CI+j461xWEOoEoO3poEyp/g'
     '+qy304Qh/+6K2zl6ogSYOOn/DgunfXA5EM/jNEJdNrA32h8TLRq5VUxJWauvqnu9M/hw5XlXWSoI6BxBN6HZbF9gPoGPFkgdrIPR+xLQUDKQ'
     'xA44zM4+Nl5GvFKaWKcToCgaNfR2wFvBBHU6RYpi+UAiBVctsBLvbHcHgmD9aA=='),
    ('byteplus', 'BytePlus ModelArk', 'openai-completions', 'https://ark.ap-southeast.bytepluses.com/api/v3',
     'eNqd0cFugzAMBuB36TmWYjsE+ixVD7S4HVpoKqCd9vZNgI5KYwWWQ3LxJ/t3drtNIXJtRD7hbgDh5PLmA8giodko1CZLUqt4y4RWtfVNumuv'
     'pp0c/cVX34v82VWQgIm1SDzWIqNOaVUvjWn03VGcmfjM+v87vUX93vXZeBQZZaOYS3itPZzzjiH/anTKXTPt+m69TBnnpHc5BFoAhWztrT74'
     'CG2clGz4PvN8JqJRV/q6viHU39PFVAEZSlZHWsSGKBqOvpDQTe6lfEXKL4mmVv8Dq/JS9r0WAle2sgoMO3g70f4BSg0CuA=='),
    ('cedarllm', 'CedarLLM', 'openai-completions', 'https://api.cedarllm.com/v1',
     'eNqLjlYqLE/NM9az0DUyT1LSMTIzMjQx0TE0NjQwN9IpKSpNBROxsQDm4QuS'),
    ('hyper', 'Charm Hyper', 'openai-completions', 'https://hyper.charm.land/v1',
     'eNqNU8uSgyAQ/BfPjiUvdb8llQNmSdZShIjZx9+voilBjNGDU5ZNz3TTczpFn0JoI0QN3zRBcG24+QKEEY1ilNonxtnwSeO+ewj7Osen6P4j'
     'WgqElcBJ6UBZNhYPKrqbApSkI4oWLM9iRFCa4/jKG7PAbo0EllAHhYuAa2or+e/ScgtWV7KCmgx6dKf2hWzKT1G+f0o+jACjeVeD0qJ1hp5r'
     'MDVJiol9f/LJBbJAPce2oAGfb+uzN87L/c6OEaNrkBaIBCa84E5oD/yDlQdn8e4vY4xkm9fnyA9TJau2GnhADjCG8Ph/Lr5JQkoOFHA2JJWW'
     'UPXRM6S2rEOoe1DGDAuQjmIm121ZAV9tDYiLapX8W/SRgu557YXu2GndVUbCRXXC8dsJiJ3UWamQdev+LesbQm+vXNq3KZ1FHjoy6VsvSzDP'
     '+R+g1F2F'),
    ('cheapaimodel', 'cheapaimodel', 'openai-completions', 'https://api.cheapaimodel.ai/v1',
     'eNptzE0KgCAQBeC7uHZCU9O7SAuh6QeNIqvzR0YF2VvM23zzrCXdMnmQhSZUsTN3rcuG6dTUkgZxjogedgkc2uBiTyhnlxRGZg9dGEEV4ku5'
     '4EyXvzRDrQvxVX4YB/BJSaN09fS7VR9txjob'),
    ('cheapest-token', 'CheapestToken', 'openai-completions', 'https://api.cheapest-token.com/v1',
     'eNqNkstuwyAURP/Fay7ibf+LlQVSSWKZhws47efXDzmK6zaGBXdzZsTcoW2r25BBYQrZxKgrRIkk00GUNfPIcTTLdUFt5TrfOf0Njk/81ep0'
     'n3nRyFo9507wYcyQjOnhITYFUELrE5k3LuQYPHAsIY2DifCwJ5otRgr2fYgFBDt6XcKd28XQg8BTpIUh2/jDS6d8tuGbdSAxPyyXU1IzdNU2'
     'HdgXajXcUy8VwBADkIby4yp/Oa+ZVIUY+fepn1/Gc9zA9CFmvxVkilEh9mDfuQ56XtCfxKrkG25oUdUzWFa2xPINdPkBLKvmQA=='),
    ('cheapllm', 'cheapllm.shop', 'openai-completions', 'https://cheapllm.shop/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzO0DU0MjRR0jE0MLEwNTfTMbYwMTAw0CkpKk0FE7E6OHQZGJqDdIEBpq5YAN2xH7Q='),
    ('chutes', 'Chutes', 'openai-completions', 'https://llm.chutes.ai/v1',
     'eNqlVdtymzAQ/Rc/e0EXLvajSezUk+C2cZIXTx4UrGKNAXkEnqb5+gqILwrY2C0PQszs2bN7ziItFr2CZxHPCvvbH8fCMElYvoKn8bjXx8gZ'
     'uL7X91yXev1CbXm1vPYXvTzDBNnzmV5hCsOgBhCPYMfZvQxAygtmh9ucw10i0pQrwJYLFAWdVEvOEhFnTNi3nG/mnK/h5VAo1lTwPLsZz+bf'
     'H8e3ZjY6pAQ30vFNXiY5k7DMUD3/nKG7jp+/eWaXiwPUDWBEu5UYpexDZjAJH+2xiqUZjylGPun/Ykl+QHwwAVLF9t1DCK7lNKKN9MVKZGuR'
     'xSmL9I7n9jRbJ/obCIQiE4bFLdUdNRSy94OEbVSplFm+koVW8F6kAu6pVu+Hkk0J3Cu1R9j/L/fOg/c9UmtQdgloiMj5Vg3IF4q2+MO416bR'
     'z85OzXir71JFTMltwdWemvgBPJc/ei4VX15s5g7aEW8OGtVeipRfNZy0I/qEb9XUoAGmDeNMuNmQ5TzBaOgGDSsu46wdQT7FHazNOe+ccFMV'
     '0hZ/TkYCE5YXHVo2yiKWDzdyyfcWY48OnIt+nNKAy7X3rh8m/BmOiO+SVgViKeOE2zFPUwb6OMUBFFv1tjtNagVaeL7giKePYScAUXQVGGmp'
     'lE6LDU6NW3HFCxF1ER8J4jYEabs9D4DKJgUz/t5WZa1LtZ62jO6nqjQZGdAWwpeH6pouL6hpluuAyGQ+GpU9sdzw8gSLNwXIPNc3Inpr0eQk'
     'ZYOPuMjvbjcVOpwlmjisd1qmVB5lcXZZWsqos7z+BfndqFo='),
    ('claudinio', 'Claudinio', 'openai-completions', 'https://api.claudin.io/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzOUNIxNAADHWMLExBVUlSaCiZidaKVknMSS1MyS4uVdIxMzUCyZrjU5GXm41QUCwDyvyUs'),
    ('cline-pass', 'ClinePass', 'openai-completions', 'https://api.cline.bot/api/v1',
     'eNqNktGWgiAQht+la8Z1AIWepdMFFe1yBCXQ2sffrDxqq7twwdzw8THMv9ttjtbUGryK8aMyzkDFMgQfmg3BnMtClGTLmUBJ2tDpx7YnM8qZ'
     '2jj1Da4Hz1bFrxEtKKdyHT1p7aPWFVz5wALmKMYL2JZRLP9wuwauNCvfxcgwFzSBm3X6D7Xw3J59LMIk78uqsYsaolehAswYHJu6DebQtU1I'
     '1n9aB8WdfROnUb/On5WNi8DlpmuWSbjPNFnySs6klVddA54SAd52MdkyJi05YYNnqZnVH5jMecjHbMYTcP8DfEEAdQ=='),
    ('cloudcode', 'CloudCode.ONE', 'openai-completions', 'https://api.cloudcode.one/v1',
     'eNp1j0sOwyAMRO/CGkcBnM9dUBZIdVKEUSNIe/42UdKUVvXCs3kzHlsrgo8egqkUzOkmpKqxb7r2rUu607YGaUX0eUmOgV2aCPCkdasVYglf'
     'iOZMFOCBr/CRXb6uhm2k6XGV0XE+HRNHaCrzzSqj6k6X4Tv6A5WBHxWO7/6dH56Xgk12'),
    ('cloudferro-sherlock', 'CloudFerro Sherlock', 'openai-completions', 'https://api-sherlock.cloudferro.com/openai/v1',
     'eNpVy0EOgjAQheG7dN2h0xZlz8aY4AkIi9GM2FAoodWFp9dCTHDzv8372la8yUFYenVqLnAorJDmaHRZSm01VkbeyUeWaXlyJ1sRZp7IqX5O'
     'EGIEbfAq1ifib/5BnJkGzxQfqnbs3QBa1/CyBcJ5it/XLQlpTYZbN742+5ETgfc0kmpywRYWKqx3usLstu519wFw8kKW'),
    ('commandcode', 'CommandCode', 'openai-completions', 'https://api.commandcode.ai/provider/v1',
     'eNqdVk1z2jAQ/S+cWWzLlqG9tZlJ20mYptNjJgcBwmiQJY9sE5JfXwkb/C2bckCG2fXuvvd2V6+vs5hmxInzlAKNN1SBt/Bmc88NVngZzjEK'
     '0Go1z1ROL19v89dZRsWWisw5fASw5yQ9GHMUuK47DzH2w0Frq12UZBAuPMioUsRYYtdYemhljoZpLKVIDzIjzHliMYMnX/u9KFmlfT0bblIJ'
     'lh2c4tBlYvAQ2szmKEReEMx9tAxblcZMsJicnfKE2AS6lXz59CIkTmzHiCNoLDMlBfg6VponGtwTv8VbeV9QK9yNiTQh6ggyoaJWk++5y5ZH'
     'JGXEqRNRkyEEQFQkRZVbD8xVjHcpdhe6XXuMNKOEa9wi/pEcYMtz/Yf6uleU6lJwaOKUx57wtA5eminCnfIErpOjoEVQIlbC0CuCVHK7BJgw'
     'iTAptAY4ExHUmGnw2czpzzsVjvnyFytYa0ZfFItpBVgvxiYn4LkYUWVhN5r5mREZM41KLOGEFmGlp2EKOj6JkpBzDWuaULq733nEQ4MaKXmE'
     'YLHUdJU6L46G4ScYSx4DXvhFHWc7lg38f8das4/NbhoQYLLPhfNXn4A1ZfTE6LtV5TtKk5TSo3N9gFNwFQjsSZpV3v4q6NRlc7d7FiIgRvEj'
     'aml0roGj9XZr7xbzwVv4diI7cne/uMgOdn24JxXSRYwip2ZLdTVwhwQmsN/HRUnkiZkJAPSc2ElphETL77cR0RfvkzCQKnJ+PK9NSZ3kmtW3'
     'aVy227mHxlp7hdb26vKN7uN7hOoDE0c9O2Oy1U80dfTPyyxNY8J5zdftya1dOC454SyjVhG3HcMpwu8s/JHshkprb6wh9JZTlGl6Hev8J9xY'
     'rqaj2+FqOL5uairCVhVVHe1DQtjuhkH51tbWpizLiXCepYgeSAaouB5YWqDZMOg+a3hsDONel5QciSDOPo/yYunV7KfcDpGm80HuqJX8QS/4'
     'yaJDuWb12Lj4F4f9ylekChi7GyAYbzpJD95MlvCi7zZ27a118+gG//bLKZ9g7dvvpI0tWlP41IboGyf2WYgndHbbx5s6RixroXe/N1Md9v4f'
     'x/JCZXEr2lr3aXCXbkO7ZDvrwZu8HsJSY2gQ4B6FIXMdRDYFXMoMwJBprbU0tNo0JoU9bm+ueEquPmx1j5+tibQ6B/d3TmuMdsnEw2S+/QPL'
     'WKds'),
    ('concentrate', 'Concentrate', 'openai-responses', 'https://api.concentrate.ai/v1',
     'eNqVWEt2ozAQvIvXkR/6AT5L3ixwotg8g2AAO8ntR38QCKGZxXiRktRdXV0t8f5+urG25jW4s6Z+tqc3mJGSFvlbTinO36bhydR/f97eT+1z'
     'ZODW1G3LBgDPdAZDDLMCrdD1OA1VAyj4aqrxPoNRjiAhe2Be8e4Iy+u2+gEtAff6dh97xj7lCvUvuOKTsX5k7AFeBEAdDoACNq/CJZE/3qpb'
     'P4H8jEElQ5NQqqAQlRuoYoa1V8ULnMOniKCy9LF/vxknANMrqPD1iEKbaTw/Ntw6cXBmdstLu9tX1YyLhJoW0PNir9CZNX80Nb8BBOTpUT0Y'
     '5RDAWcfjSEUlSqHSQseuiQM1j4KeeD4uyPvv59DdWDzQZyMCbKuh5swqxeJxfPuPargesDCrJK4QxT8WHJjzTckxKvJyr1hjWzVNXE3330Xp'
     '84DelTywPvUHNOxWNQfcqlpBMLHhqKyPuq3BAwtS+6Hz+9ZEbH73Vx1gXbPgZeV08CGWg6aQwSJuCpy13TR0XNSHgvHZi45/Na5EJbygQM3H'
     'vhoeoOuX4ouKqRINnaCl745/LsUUs+FG7MmAUAApdn3kyqpW+gigGRT2hAL+5DuKUSoMKnVlPkYrh33d1m0HXuicr+fGrgJB8+QprvI/Z/t6'
     'C508dA9AzkIu1DQIogctFW8m6Wf4XIKuFRJY6TeED+g3Lt2Q4L+EIy9MYce5k3xba1dmsKpbYFeba0KaHoXpjOj0XvVYi15lP318gJpDNtv7'
     'ErZRo+LqpH4Uh3S7rIR4U5pVd1j2igT2jPTyhfTC41EFeyYTqC50E7IfgPO1RljzxHVfU4CzeZ2OxF+2sDcoBtZHx6ehvj6n7siVvHVxrM3k'
     'cNRv658VGKYyb+6pgoCJpVx78NahAmAzweI3Wp1hkdQOoh+pODlh5FrooetZYIKNauXRqOndf0W6iOaLTXzKNScIFEIvn2ylr51pC9TNDPDX'
     'V0/WhhXq0gL0zXOMcznfGOL3sXFivYjA1cfkZn6ClQxpNa67BL/M1wIJIFfecyR+VXkaL3qgrQjCKUXIPasM3F+tEvKYCIzolhaa7RCfy3dV'
     'bC/Pd+DBhFdDQYBQhgqKdsvYVuLGhmE0URueL8qwuaj9UB7dz0lXdtHyNn3J82zn+WdvguqpIG+CER0vGg+i7Bq/2en6oAxwsWBg1djJ+REs'
     'l1rpL8pwdjlY5cuVpLiZU3/CjQUunF8sY6+afSe0I50f8fuCs1CIkMDCLAl8SdASTTADizzowgUR8rryPwwc6tlRdSlk/kU0f9Vx8X5T+6m5'
     'MQDOfqZ50uTC4QzYqcz6C416wtxL0HWQesltP5+oC/+BHygujaRSuFz0mvz45d25UGh+6kDy18mGsGMQut0xUArVLGG0bUXevSqA3L1n9/vA'
     'cssyvqXuQcEmySJvLUu7ZJQIQIh0Xe9XI1nxem2Rszu2vrbgNlRc9nFbfygDwFAHWdBsrQ7DY4rgRABIdbto4xDtbk8H151x0MX6nuCInL11'
     'tZ9UOiiDDKzw87DGSs060pCaZYnM19ZIlTRMfwqMwGRDKm2c7J8XR66SMZUENRcrnh/T/DAJtbAuEnWpXEqckUCNNi/gwKRamkfQPYPxajzR'
     '9NMD/vUSp5XEJP3RjNWLSNOo4b7GXI0HCDKKypNGxXJWnkKyS+4bpQ+CxIH2vuAQMSPcd+FCGlqoCQwyDlrnDF3O2lFWFCmX0h6FzUe9HStT'
     'g/8AY91BH0gD56kcOpvsfjGU9vwxuCHvzz8JXWfG'),
    ('confidential-ai', 'Confidential AI', 'openai-completions', 'https://api.confidential.ai/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwE123nMTiDF0Dc2NDJR1DAzDQMbYwAVFpiTnFqTolRaWpsbEAsewT7A=='),
    ('coralbricks', 'CoralBricks', 'openai-completions', 'https://inference.coralbricks.ai/v1',
     'eNqNzTsKgDAMANC7dE6ksdrqWYpDwFTB+sGqg6cXXAQH8QCP573ikc95Qlm7GSnTeHDcRQHpoiqdBTKkXQ6BYxLY1l0a8KoVWZLIgEeREYbI'
     'qcfAaXuYqU1O9gaf6rX9ZB+guQDGlEB6'),
    ('wandb', 'CoreWeave', 'openai-completions', 'https://api.inference.wandb.ai/v1',
     'eNqdk9tu2kAQht+F64z35NMtNGplBaJWSNygXGxgYlbsAdmbturTdxwgLRX10t7MjKX9PPPP/rteT7aIhx5xD9qwe6qXQ73KMwEfre53IKTI'
     'J3eC53VRle85dq/4Fp7u1pMv39CzIeSgihlM1SwBxJ3xe+NbpzdUYc8av7f0DRKWTlubwJMjc1ElfuG/mq3R7HHV3DdTeEQXYhc8qKyA5esB'
     'O1jNSTknMUKm1HT4YnETTfBshtqByDgUXBArr23iRdv+Zi2J1j+0gdC17NN8AUWmbmLMs4O2095EZKcMeSahfiZQCV7Jc7qc9P2WVVaDrEiZ'
     'LMkb+TmNDfafW4DPXQBeiyQ/cp1z0+6iH8yl+Mmbl3PfNsnRWbxSYpy/FC5Tg7sQfL8Lkbo9GGfgQWYVfAhbHN3uwniz0N+nDTtVsFCjwJU2'
     '5Sjw22WXvx71CNCG0FoyFDqnIQdZEpLPwMR/oZRIEuGAnlS0hwih74c3mrDtH0DyvMOowVrtNJsPkUykoCLrNL6nMxsaT8iac35OR/wt/oUX'
     'UF/gV7of8aefuqakAw=='),
    ('cortecs', 'Cortecs', 'openai-completions', 'https://api.cortecs.ai/v1',
     'eNqVWMl24yAQ/JecjR+LtnxL3hxkm9g8S8ijbTJ/P40ACckINJfokAKqu6uLxl9fH4+/yZmg76rsHh8ngpMizbNTlqYsO/XtwKc/v05fHzfO'
     'Xx3nTzTOeEQoSZxFCcZ4vej+6lF2Zqjs+rZUyBQrDKHFG7RpRSPRqxo6RPMzWbZlNM+KNfb3Hy4TxNILKtklyJq392YBEEZwTk/fZdU5HKsa'
     'pWcnDh+7O6+FFChBkjcyeKIOmR4J2UK7pgoDoUYHKjRzfPy9tc2dy2Poa9leIjEJ+ayEvCOgWpdVtWBpBgpIfFER1PM2loCnqAV6MgC/2vcy'
     'raCKbF3+oJq9q9WH98oVk9zRVfGuV8nrpm9Bh+ycom548RaNsXBtHkuQ2iaN6Rp6rcrhxtGjFM8BJJcqMN5NTi2UgipUwcYc9scL3Mfj2VTi'
     '0goEnWP+XZBPirdiN8WJSs5w7RopeR8na+DNC9o3Cp5IoGqQR/ojTtU4h1KQidxjGR49hAWkDz/SxVoA7Fz4enQjAW027BABDY24l7JCdTTN'
     'HSO0yffzzA/wXDVCJe6PXioDYHhjuSbha05Ork3n4ZyRSCArBUX0YyNJzfaV6Hk47XZFdiB240puOqn/akthvwM2Z6FRJVtgvDU27RnOlw6I'
     'QuGvzY3PXULTzGM61mbD4nSqlaDi/8p1rFLkaG2tT9b8JoZaHfNhQ/NF6IrTd+v42ivT7QV5M+67m+IsmF272zy5GJBnclolOI8muC7hhmDk'
     'gkQ/M/CaioHSDBgkK7i+LrypnW59WINZMDwt3ySsXJ2DFH2GE2riT6YLQIk8nAK7K/vMITDiVEuPM+uqziqn01X1OYViPruuBFQOcJharIUx'
     '8affylDvPP21/p4sZkwxm7D6s8uXhPnKUdxEiRb7RrKUzeLbPkZLZ4y63DQlNEJeMdJgAiryLZhS48GzI3DZjCVMm7b3dc69vW+3LY5su6qm'
     'sgmz8Z67Q7KT8BjTdB3qym9+H8r2Bu8hrO5GjTWfTX1sYaayjBSWvK3wGzJduASEqmfLSHBzb6Vzb+2DtapHUMXkWpQuKnLGrEXVKnFTdNHc'
     'pXEEUuEfKoJJvbY89cG+0VchZ+Bejdw+No2DhASZDdfFLVeDzyIwWGR7CBeRHtLnbE9QK3P3mD2Ccz3elhrzzeCFsz1zbH5cR5/wjOpieijO'
     'l2UPw19LeoquD1FzNfBoX/W7q3trMHjg0mRNMvNKftGQngHo/wwMCry6zgOTgn5RwUxHbfDq7vMmmU3tOWXSzaerKfWe0DKFo/PNLxarvkjM'
     'zxoxkGmfEPIlftxQUhVK0EW6ddlZuAJVVcKYwOChkmNX/LZt3P5amzbUAI0QJjMti3fMXVn7IWAtrmZLS9iDnBLX2DIYXLaH24f8+gcYVIy9'),
    ('crossmodel', 'CrossModel', 'openai-completions', 'https://api.crossmodel.ai/v1',
     'eNqdVtGSoyAQ/BefHY0ImvuW1D6wCVkpFVzF7O59/aGJFzEKuKmK+ECPPfR0F6dToJg4M6Hi4gdHCVwr2hVBmBzwkeRZmBGSZqFqezY+3sJT'
     'QIUqWtnwc3yuaH9h0EkhmAIC2YAbf2GCjsNiB8qm79ywD1ZzweP7AgWreF9bCcqGCaoBjYIsSoF2qqUDgGx+Yqhc0+/4sUKNn5RQhhKMzf1/'
     'Yahf1UAivIc8BsGk8CePfMgvEJ2s7Ps/v5iIhwcG3euTfvonRUlmp1/8XFr5wewtLEFn2r47un4ZjSt9r5ieDWQ/3tns+p9qAoq1zpGQUnSF'
     'VHHJaw5lqlFNK58fmVZ7GwXlZa/bIPY2FvScEm5bcMeHoOrFjtH6BauHvx2cvjmVNdfeqyXcUJQtIyhJk0OOHBhTmzXEaNlWloCjPAjJnc9j'
     'WfdHGh1B1nqE/xN6NLFS/sJY0zFWxtML3Iw0fVjsiO1n7GF3010Dx19E9mSvxC7NLOfSl1OwRYtBa/vU5vVfKl9p1a3rl/nrZyTcGoWNod2T'
     '6mlE7s1CxRWzCrFMFUeezFrJl+dpTzmiPeGRcguE0+KL/e4EmctGrLJtZpr3iCLHCG25wHumc2iqvptJgN03iVFiNG4kCbJXN4b1rq/ZwVrK'
     'TNFnJIwJM1QjE8BTZeIv8NzDhxWJZ1rp4EEWqQwG+p6iTzMIsc8UgOr1bWNP9X1xO14D9J/dOPva9vrbPyTcaFI='),
    ('crusoe', 'Crusoe', 'openai-completions', 'https://api.inference.crusoecloud.com/v1',
     'eNqFkU9vgkAQxb8LZwZ22T9w1Zg2JpSmNeFiPKxxXDeFXcJim/TTF6yWoibuYXYO835vXma9DnaIjUf8AGXiRd+vhr7kEYWnSvkD0ITyIKSE'
     'ZyKVIcs4ISTs2iOeyiZ8SBjEp3dXbD/Nzqi4KJeL5QwKrF3XOgssErA6NthCmY/uieyX4VPAtzLgWh0/5y8gIjZ6/koooyRNppK3L7TxUFiU'
     'QZLOgwv43vAVf0xzHt6ryt/G+Z8jN/rQWWM1MDKHGRv9zt8DBBTKOnitrYF3VN5doYQctpFCMDndXDunK4w11rUCDoxuwXR/3ixJZTYVuAZt'
     'f0PddOC87y9PtsEl5m3azQ/1uKqR'),
    ('drun', 'D.Run (China)', 'openai-completions', 'https://chat.d.run/v1',
     'eNqLjlYqKE3KyUzWz83My8xNrNDNNTJV0jEyMLEwMNAxNDY0MDfSSUvMKU7VKSkqTY3VgatPSU0tKE5NzdYtMlSCKTQ2MgDqwq+8zBiu3MLQ'
     'EmY4mIyNBQB/ESxy'),
    ('daoxe', 'DaoXE', 'openai-completions', 'https://daoxe.com/v1',
     'eNqFz00OgyAQBeC7sGYMPzPUuxgXpiWWUMWotNcvlJimqbYkMJs3H3lNw/o5eMCKGCeRzzbWOdrX0/KGnW9dvFgIU1wAoWZcipKSqv4K99MK'
     'lEEp6DhUvtVvSosDCf9IdnCjA11JmOaQrr07+8g7WNPJcEOkzW6dJYyjXVMh87uQd4MDr3IlZZRE3MYeeu2cj8kkUEJRYmXaKrbBT7p9Aob5'
     'bDQ='),
    ('llmgateway', 'DevPass (LLM Gateway)', 'openai-completions', 'https://api.llmgateway.io/v1',
     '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'
     'fyQ03Cg='),
    ('digitalocean', 'DigitalOcean', 'openai-completions', 'https://inference.do-ai.run/v1',
     'eNqlVkmS4yAQ/IvPLofYJPW1v9HRB2xjN2EQGi2efv4ghBetoBgdxCWLKrIyC76+drxofipTyhOcFG/PAkzZ1sAO6W6PEvftEc67pala4X7f'
     '+5mw2hSFaMKBphQFl3AtG0gPBHjdVLyLYHER2CZSm/ARGSaHufCjEvYseP0ssrgpWVzBFqW5cmXRnGXpHhGUZHilLASNqEJl3aSWcCMWXFbm'
     'bXO/DrCVuChxaqQp4Ci4nqIvXNUv+FmIshbiBndqt78oXv8ASlAWyFIIbZrK5iAHBnVbigruKhAzIZfZ2B8ub228UACF276sSLYh0SZ1gWqL'
     'rdLy9grUNNOfAM2Duv5H82i9sqvSFkSWahrKzIM3qLGTOiQ5Csb8+SsKcshB89+3gv26xKVXepIRFNp/oXHr5HjHxrfKjssIEY0Ctmi0w0eM'
     'mqlJvX0m551rsB2TOMWI0scSoNJLbZ3L16yBVlk5A2PJcfcYrX7pE7n/ctPoIY9OVfDCgNGF3O1Txkjq//OComMXkJy+OHpWNZL3Any2eQGO'
     'tNQG7tgOVLfvWhN6aeLueh7CIsYVPdiLAfdl5OhjdLFdhdbcckHQJ0grGMzSIfBJxOBo1HG929MkTscUtOzaEo3fsrVvywaDUGfE3iKL1PRD'
     'igH5yI7AUTbRbxT56UqGwTkInMxZ/MYfHPcHj4avQrXsbh1lTYTo51Nlg7ExtQRxb6y0c8JjiZnDtHPGIilPPzs3I3y0HukfKn0xLlGAe/dC'
     'CeSZEQUbiyKlq5xuM0E0cJNXTF0DdrO1x9HkI10eSh0axcENedKAZi7mt01p/+ygmRuLOEvz0ehQirsho/ldVPJ0m+vleM4Y4mkI12BQdKXG'
     'b7qspQF6tdBuJ/uAAU0iX3nPANwJ8/2GemvA9z/TQSL+'),
    ('dinference', 'DInference', 'openai-completions', 'https://api.dinference.com/v1',
     'eNqLjlZKz8nVNVXSMTIAAR1DIwsQlZaYU5yqU1JUmhqrA1FiomdOQFFBiW5+cbGuoZFBkpKOobGhgbkRjIKoBJOxsQAnMyBO'),
    ('dothoosh', 'DotHoosh', 'openai-completions', 'https://gateway.dothoosh.com/v1',
     'eNqFkMsOgjAURP+l697GPsFvISwauWDT8kgLfr8miEQidTWbMyeZqSriXe/AS8ZhiiOh/KJKXZhPtjYkpHNcsKYVaRCnhOihDTbdd1pepeBH'
     'uMPeDQ4U2NiNww4breUJK1l5VGdpvdIQ3Iz5ynvmv4ErJlgBt7F5KYURXKktTs54qO/vfr6xmU1GWj8Bl1h1zA=='),
    ('doubleword', 'Doubleword', 'openai-completions', 'https://api.doubleword.ai/v1',
     'eNqVkl1vgjAUhv8L1xyhLQVuJUZj/IjLMm6MF83osIFSQ+u27NePolPQTR0XbS94ztPz9qzXjlSq0ltlmPBmQgqYkQGCVa0cF/lBTKPwtJt6'
     'z9tl466djPOd5ryAhhs152d7ToOGHZdMbwH5KLIl2s8lcWC3XgXJDfPkXnPQO1YXoHa86kgJ8iPsvrFSPyy97ftiAlSde5P5AuiAXCJHYQ95'
     '+uCVZxcyiAFHCYxXsePiEKMg+BW4cFxVf6gdmz74MSJX/fRxGyBIlfFSewub46QUUvIaiJ84P8Z/iQ9P50cE3VOfh6awQ1OQO+PSDwYfgrwZ'
     'TvUuMsG8ZTodTYew5FKZWlVA4KU0NQNK/QSGlCawTMeroFMMx9f37TxkCKSBhqT/mCGl5OLKuVJ5yb2cS8kgAIISEOYEEByF8Z/TQrsSyJQx'
     'n+aW64xCOgfcwhgnMK1088urOeZ1yKmjbrvcbL4BS8cbnQ=='),
    ('ebcloud', 'EBCloud', 'openai-completions', 'https://maas-api.ebcloud.com/v1',
     'eNqLjlZySU0tCE5NzdYNM9F1y0kszlDSMTQAAx1jCxMQlZaYU5yqU1JUmhqrg6o+oCifgGrvzNxMXW8jPTMlHSMzI0MTExiFqszdx1fXVM8Q'
     'qMjAyNzUSMfQ2NDA3AhZUSwAUjMwCw=='),
    ('echo', 'Echo', 'openai-completions', 'https://echo.tracerml.ai/v1',
     'eNqLjlZKTc7IV9IxMjMyNDHRMTM1NTbTSUvMKU7VKSkqTY2NBQCjrAoL'),
    ('edenai', 'Eden AI', 'openai-completions', 'https://api.edenai.run/v3',
     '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'
     'w/N38Uyp3ze4JeWrOb//BcgnGaQ='),
    ('empiriolabs', 'EmpirioLabs AI', 'openai-completions', 'https://api.empiriolabs.ai/v1',
     'eNqVls1y6yAMhd8lazMDCLD9LJ0unIYmTEzi65+0j18wdgwOwb5dpJsv0pF0JPLxcdBDJ9G5VlrLFhHEEeDjISOYFTwXGdBcFFnfDnL8+Mw+'
     'Dl0vm2o4qTsC9HWp+kNGBSWMZQQIzmn2XdXdQn8P5wHp6hc9KMI27vg3s0FgrW7KkpqhizpfukbK06JkShJ84yRl00l5RQ9mpH/XVXdBxGCe'
     '/hIoEas8tmKpj2O9ZGE5ZbRYFfvvR94YAn5EFdi2ONkAeflWfFqy7R7iCyOYbUeAnGttxuDFiTXLCTMZD1lZgCDxbLK9KYlq080enXpTLn6J'
     'Go7rqrRCVzBk097TCp4Vw9z7dCujw8IkX0wRHZbSd+sdYQWhoe7bamWMuDbvW3vRVQ3vug6oQHd9UwuPBTd2iPGz+9PGH6mxtD1bYt3bNVV7'
     'NV2EfXLtmHCJ6dMrMdjZDv6nDROaCDqTND8+70Tkpky5N8zpO8i6ARcEXtwTfiW4bu6yTSv8KiLoLN3d2WT9vmRneZwD2RA9LeEeBflqBoJz'
     'WG2QSX9C1JTUD+3RLAOlJS4hRrop0I0p+G4lW24NYZKGXd3UFPV1P8n1uxKtvqmHLlX8cqTSx2k8y147d6T2R+8yh31ynNge0MrWG+aYw7qN'
     'oiXEH5G5l2KpRbxAc6z1+0YEFCy2SfN2kLQ3nZEMRDHNGc8ILWzuMOBZal0hhqgwyVnyPEzT4dMKUYEh/atjLmzLHo7j4T0vhcCFL2OM/YK7'
     '2Alaq874vkadruravueTYk/HS+R0H2aqTHfLLTw2734vp30X8wzi5LRvO8jRoHtAu3kjSfgbMhhqep7WUMzbTmMrTnegv3tY8XiO/u3bEJK/'
     'KfR2f1Rj690lfX/uXEy+Sm7Mite7t4QcDy6Q3PwAdbFXPhpJrb7M6+huMwDGMKEuaMg2M2mDknhQ9yuSP/evaeVDyR/vBkz/PdWff8zilWQ='),
    ('engy', 'engy', 'openai-completions', 'https://api.engy.ai/v1',
     'eNqVkccOgkAQht+F8w6Zss1nIR4wLkrABpbXV4oBDdnoZfby7fxlsizZhnBuQ6jgrlOCos7bPRCTThSh9sZZZY0Rq67NLfRjrbLk8ghHDWI2'
     'kMsmSoZmdwJKcYJICB2rIq/bCdvVBzDpTHSlxZH/3FWVhxIqedk8N6eo6mIoJPfvpyg/eJY3Keysx+FZBL+QzwK6RiX1wK7vE6mTi5scc6ET'
     'mrXLHhG/lo/F/ZCGE8X2dX0dMWmnwzN6WrHqxwxdPwESMqta'),
    ('entrim', 'Entrim', 'openai-completions', 'https://api.entrim.ai/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwEz1DXbecxOIMXUMjQxMlHUMDMNAxtjABUSVFpalgIlaHOBN0Q/OSU/OK84tSU/AbVpWYqZtflK7v'
     '7uOra6pnDDUCm25DY0MDcyMidJOmBY9VaYk5xTg1ElAdWJ6apw8iTHSNTZ10HY2dQBpMLEzNzTCdFQsAXcx30g=='),
    ('evroc', 'evroc', 'openai-completions', 'https://models.think.evroc.com/v1',
     'eNp9kD1vgzAQhv+LZx82Z2y8lqFVlCC1M2JwE5dawjgCk0j99XVD05SF4d674Z77eJuGvF3twH5EZBqwrAhFhXlR3FMcZ3uTljbkyzgIY8de'
     'DjXIDAmVWKDWNBc5L5F+mH56NNvLGI4sxeZI76Y4mt44Vi8V1PbkZg8ik5Cj3j7IhzBMnyEmfO+8gz1mahP4964CISt4Eo8NSkqh1v1dCF1v'
     'WWe9N1AAqkQUFbj4BwkslV5D4WyHdFF3jhCmKX3B38nv8EXXRg0Xd3KGHXqTdohMQMkr2A3JjfkY4flVE5qM4Jzf04LftG2/AarshLA='),
    ('ezkielyna', 'Ezkielyna', 'openai-completions', 'https://api.ezkielyna.store/v1',
     'eNqVkc1ugzAQhN+FM4vwL36XKAcTNsSKbagNpH37htAKKASpPngv345nxqdTUiG2EfEOA88IXK2ONyCU8CQl+eukTPFxdKHH13VOT8nHAz0H'
     'pz9njMrnFl9jNTrjDXC4fVWhqdGPOFeikKkUgsk39EWHslmwjBZSrVnj79b4GihEp61NUkE5VWrXxW7EnBTHEWOHLQhoAw4GHzO7Y3zngWPt'
     'n6QsUzP9tpax6xU56RJG8oL+0bUORMb+gW6gq7ZxpvxgKqPBo2u60Hhg0NsuaBAiL0ELUS72qRrHen/yXkBr+3js59I4p30F+ped5OS2vEXb'
     'z99pNk0vHJy/AXns2U4='),
    ('fastrouter', 'FastRouter', 'openai-completions', 'https://go.fastrouter.ai/api/v1',
     'eNqdVtuWqjAM/Zd5NgK9AP8yy4eiUVgCZSg4nvP1pwU9CCNtGdeS8JBNk+zspJ+fH6Lu8lY2xTE4lqI/IShZ19gB38cfuygcfruIpMZ0bY/D'
     '47B7A5RNr9ww2WAtiuDSdBDvKQjVtcIg+Cri6xvrwDwYUJ6BoNl0AolJxNjc/yLlpcTgglVRF8CgRlkbBEt5Eu9izmlsCYn4hLRAKFna/Zch'
     '5X9OrbygPawl6CjazJFJhZ0Iql4hYJVhC9E+nPw5YSRNHSSeRVaiZpFsYDGCDltXySopa5XLTqOuRVXAlWpc08opvqedw3TulbgHDwuVgZ1L'
     'ofIpQK/EclFce50Y35SYk9l1+Ww4CMq+1uVjnt5DUGy7Mh0R3cGc0MorsH3yseOP4o5mPRoPuax2WWSP6O8QUVlpT7okPaJRmJD1DGJrBpNQ'
     'VCPaqxYKeWnEN59eqak9/rmC6Z6PSUBZdGjX8Q+xOGTywoiewD56XCCcjb7wHzvWBnglg1vJWNXQxgX06KrfrC22T39FpZXFE2KjEK/B8wVu'
     '7DnyxpNoamS8O4tSrVSaPwGezPCNU5gYoTy26Ltl+soifQk89C5s4jt1sr4oTxCaoUB4PGz30azNBOMYkoSTp2LndZwoq4RenzTKoOj+J0tJ'
     'EqeOXUNM8EQTPM2b+RHvEJAXl1w1iCc7dkYbA/MJ3xVg/GtRyw3+W+4nj82s/3gr8Nva40q0N1EFowF9hrmcjem+zXpN68x1b5x4t7M+S5vC'
     'UZ7w7l8n4u8aebtu48r/s1taRioFEQkd7CwATv81zQ/KHAcFcTQb8RqlPzGzq6P9Us/GewZLjOuL7odcDod/MrTrww=='),
    ('fireworks-ai', 'Fireworks AI', 'openai-completions', 'https://api.fireworks.ai/inference/v1',
     'eNq1mNGWqiAUht+la1kpaHmeZdZc0AyWS0AGdGbO2x8t1EDrANpNduO3/n+zN/uvt7cd/vioW96ofVFK8lPLSu1Z/Umo2l/+piIBBcXqsosy'
     'mMIcRYcsQ4eokS25frxHzwCfhAhFSAW+RxBIYJLuoiRO8+x4iFCexnH8X56s24bIx8DuK/ndnqpE3bxGaxhal5WVvGT4F7C7QsJDh05dCWfK'
     'QCbG11GUoCQ+Qmdv+n3DhTNEayh5RUt+BhD0fiYnbh02KDEpVlm9mvXrh/AUdHWdDPkVtRsXY1hyTyvj+9pFEGR0YZ2Nn5WWNhIzLEtOwNC7'
     'rZoK63fSC7RQ1HTcimFKQ/u/KlkJKtTNpZD1nRb9dC22gbF6L4hFcUNUAMS+GJCY1Vl3k6ucOcry58h7tgni5Ljt7doBN9oEN6B9HFtqfMFy'
     '6dGvoV4nuMAqfGW1inTasKxALQj3Hv+xLU2OPXNedwlhJyJBEqxFv79Kw0LFNz29NTHjtuSRqSowKmjKvPODeEvTuYGwjVBrQpEmzfZ2galy'
     'lmIXJoRxs0MexAh/1N3dAVcJWq9lvaPejVVld1N3cROJHECRNgD/yU67gaA7xhXECasbWXNAy/Ol4X06QiIDKD4BjCaqr8/nWF1ET7Zl/Zq1'
     'TdM+MfeacodT8MOYMXB1ANwi+i30VLgec1UHp8juN0gC+42hH77hcbATRnn4Azo8jSwH9wWeb+HtXLKEXLNTwnn2LYFuLMC/i/4PgGFuYN7X'
     'z/92MHDmrTBnvv8Do043Dw=='),
    ('fortytwo', 'Fortytwo', 'openai-completions', 'https://api.fortytwo.network/v1',
     'eNqLjlZKyy8qqSwpz9fPSSxOLdJNyilNVdIxNDCxMDU30zG2NDYyNNMpKSpNBROxOtFKKampBcWpqdn6MIZumYmeoW4aUH+GrqGRoQl+7YXl'
     'qXn6IMJE19g0STfROAmh3tDY0MDcCEl9LAALtTE9'),
    ('freemodel', 'FreeModel', 'anthropic-messages', 'https://cc.freemodel.dev',
     'eNqLjlZKzkksTUnVzS8oLdY10bVQ0jE0AAMdQyMLEFVSVJoKJmJ10BWbE6W4OD8vL7UEqNyMFLOJU5yRmJldClRtqmtkYGQK1GCopGME0WVm'
     'gqopFgCwB0Pk'),
    ('frequency', 'Frequency', 'openai-completions', 'https://llm.scalefrequency.com/v2',
     'eNqLjlZKz89Pz0nVT0/NzU3UNdE1MkvSTTRJ0s0sUdIxNjI3s9CxMLQ00klLzClOhZCxsQDJVxCS'),
    ('friendli', 'Friendli', 'openai-completions', 'https://api.friendli.ai/serverless/v1',
     'eNqLjlaqSszUzS9K13f38dU11TNR0jE0MLEwNTfTMTQ2NDA30ikpKk0FE7E66IqNdd1yEoszSNKCoTgtMacYoTo9Pz89J1U/PTU3N1HXRNfY'
     '0Ek3s0RJx8jMyNDERMfYyNzMAsn4WABvsDb6'),
    ('frogbot', 'FrogBot', 'openai-completions', 'https://app.frogbot.ai/api/v1',
     'eNqNldFygyAQRf/FZ7cjCsR+SyYPJCGWUSEjmmb69QXRqE0FMhN9OVwud3fleEyunN815zU8MCC4NUx/JSnKxl9alNi++m7g4+OUHpOKt0IK'
     'wMC6SknL4pIcaEoJKegWvTRsuHL4YqIegABZhFFevgvfe6DGg1aNBckuOMlqJSXvw7oTru6DjjXRDJL5PTguaNVhTPddSM+lWkC51CCU642d'
     'G26OhPxH+mECqqY1YLHSdniBskO+i7+BN9bonWADsc7HI84CNKLn3jO+VtCIQGrRCqjXfqf3WzFIbNUs2POuY3FoRMd0qjZTY4IiWWxrRzX2'
     '1AZ+1obZsie0JiSC8qiaYij9outvx71TyQyV6HPWHZ9LUMZlfsj39FwZc6CGIjQQZBE/9RgORjELFBGDDSlJcRiUTCo/OHcvssGYP38I/r04'
     'pjhQejyGEHJSwEVd+dNrZRtEQHW27YZ0ZXt/Tl01zNVhvnLQcWYOIGQ1b+Mt4bRIKhla+GqjzZUyTlO+m+i4iw3IbYP+dtW2822iSmsww3FO'
     '5uH4d0ZmMgy6OPMPEvENW8FuljyoMYCXcUPU3NPrnE6/bzVHDg=='),
    ('gisoo', 'Gisoo', 'openai-completions', 'https://gisoo.pro/api/v1',
     'eNqNkcuOgzAMRf+FdcwU8iD/gliYqaFR04DyaH9/GqjUWbRAJMebY+seuW2LkW7GGRCAfpxcwaqT0LJRTEnJFYs+0fJ1rC1+LaYzwQXNNYEE'
     'meHlsarWuX2iw+QcxcP4NKewD49zBAUYoscMyu/gasdLDYPFcDniN2Bv6Zmh2s6A1vTY489obyBL/g/m1amp2YA2fAgi1yBgTaTNNNlRlgoi'
     '+V3LFxomewy0ye2sPBPNgegKdwGzn952XIvcvthVGX4W3Q099vUgjxVMbF9alMspRJNX8bpRemWWDF33B2KQziA='),
    ('github-copilot', 'GitHub Copilot', 'openai-completions', 'https://api.githubcopilot.com',
     'eNqLjlZKT83NzMvUzUjNySzNVdIxNDCxMDU30zEzNTU20ykpKk0FE7E6cJUmunmp+XnEqcyoTCnKT08lUnVyYlESAZOzM3MzdbON9Qx1C4ry'
     'ESphNEJtLACv90IZ'),
    ('gmicloud', 'GMI Cloud', 'openai-completions', 'https://api.gmi-serving.com/v1',
     'eNqNUsFOwzAM/Zeek7ZxkzQ7IqEhNCoNIXGZdojWsEbrkqppBeLrScbG6GjZcrB98PN7fvFqFT2/K5OEkMUCz2vpqgiRlAqWM0QykuaAurZX'
     'h7BGF/2F/IgQcCCUjjZ/So1tu00engrMYsDzpThN5yfAm6zdGbG31rjKdlInO73XeAdxjje2VLjS28o1SpU/jMc0HFBoo72su8fkWOEiO3My'
     'oCDEUKQ0XdXaRm+STS17z2Sb3mEaH6QeHiIgQpoyIh8zYiirVKpxSu2wX+ze1y+hfqWXjmeCBqLbsMvWnjcbRdpGGQ/aNp23n4VmNrnPL+cX'
     'wfkFxDxCnLGMH+Nw9pRteYRoOuMTLMOLIN8XASnkDMaNG/lPCBxkxnkqxjF/pDlrjOq8OH67uOvSphz4h2T9BVFNCGA='),
    ('gnani', 'Gnani AI', 'openai-completions', 'https://api.vachana.ai/v1',
     'eNqLjlZKLcvP0y0z1jNV0jEzNTU20zE0M7Yw0UlLzClO1SkpKk2NjQUAz8wLMA=='),
    ('graphn', 'GraphN', 'openai-completions', 'https://model.graphn.ai/v1',
     'eNptz0kOwjAMBdC7ZB1XduIMnKXqoggXJFKmlHJ9SigzG2/89L9d12olcsgiWxi5IuhSmzdKE3J0wWsbGRH1cDpLGY2u1Tr14CqrtHF4W5Il'
     'DEZ3bcovdLzIzlYRTFhO0BtifsDPMOn7FhiEJ+eds15HWnyhEgZjeibd4R8TcYqZe6wJPs5nlVn6DgPscwYyb/L3g+YKNqdQiQ=='),
    ('greenpt', 'GreenPT', 'openai-completions', 'https://api.greenpt.ai/v1',
     'eNqNkt1ygyAQhd/Fa9eRBYQ+SyYX2BDDCCYRbdq3L/UnRmNsvJAZ5ztnzx7Z7aKD1hevdQlfLCFwtMqfgCBhcDpX+ieKSdo9MWbhI4ubutXd'
     'ax+/1m6rCuuAJw8QQfl3zKDSOAMlDbaX+jxlYZKL7H6+VvzDrgZPiXgnOB34RT+EklTghuAt9Ak6KuufDddnz1lnKuPUNzg6lcGRoZTzyc74'
     'plYWnD6Y1gFNePiHMg8i2ZtnVC6KuN50RZMMKM9B0YAObVEU2cK90M4ptkX0ZhzohwhuREx2K5OLWusK6mhcufdblNQzUKvbNndp4Ox92DbN'
     'N8EuIWC3LWIOpgqNtZ8NIE/FIm2v7N5TFhuNd/xh/zsz/gDvlLWhfwRk8yHZpn6YMez7mrNWORX8KYh08h9v0Ur+/S9XvzHm'),
    ('helicone', 'Helicone', 'openai-completions', 'https://ai-gateway.helicone.ai/v1',
     'eNqVVtuyqjAM/RefidMbF79lz36oWpWhgAeqe3/+6Y0qUKvbGeGBJF3JWkn69bU5CnEdhWjgTrdkk+GCVgxlRZ7TIjtxOQr3/M6+NgfJb0cB'
     'bJtDf72Nm4wg88sKZp5quAn7MKbnoW+AAYYTHxUMgo99V3fnyQWFd8Kr67uYJ334BWRn0dZdDRSuQ6//4l6LH50LYlVeFj6Z+UlXBfkWw+HC'
     'FUiuxKi0PalMaFuC5QGTfX8Uv5uMOSjeIRb5ExsXDQz0pHlTtzU0BNSl7hpXi7ywRXQvR9Nk/cTShdfNLdBU4R2ZB/am1kzXPQeCSI4Rwgkf'
     'i93UOdSLkrKoFiDOstUIChOHlDnJMMWoJK+RapI7oVKK8sbOMIBFO7JLef37ER2FuwRC8z1wQvZQd6P+elChijG+n7sCgxKDJskofiaRRcpO'
     'vH+W7pNb2mXOQFSJc0STbtAO5TpiQTBjM+gBhCtTJ34VVEjXic7KVJBlznP0BopLAD+KitZ4HPCOd/377vhbZ34Q722XeYGZyWZmUFAVJdGI'
     '/TgCJmi/mbSdkvgU1Gm2snS8jf42uGPNVH8AGqPN8O1fUcKta1oZfrIS3aMnyccLyFqJ+WjN49MKlRg/8MdihyZT3RkGrIgmvW7FwI2b44lG'
     'ZNTWOkUuYWy5lGltLMAncT8Zu+n2env01Jl4DnFklc2IT7G9mGvvhxklD1kwtCtQVBVeD1rxBp1/LurfM98ViTx6mvxstMr0hHRxdMlKUzK3'
     'EdZ9ysxe/MDIz4iUpZS85bqlxkN/U6Eej3W1Mmz5XQz1oUnZei7otvxgIQX1DhiOWpK1lOAOK23jOlkahhYEPe2WYGbBLOmhUXrmwdyJdEvN'
     'qU/dH7qCrXmf++iyjFyjF6EylBRltXSauk7y4SyAMNvc6wvAupbTcoc7iVwrYvavri0PW70brFT6TzbElC6GylWIdyqd68rD1BTUbdg/bj2z'
     'jZv29LfqFwPW5eEbKDHL7D0hfvWbG9H41lgYTScmLS22JKyLvhoJvavszdtnr3N/E3gi21899VZkiKIycG675umg7//zv7vR'),
    ('hetzner', 'Hetzner', 'openai-completions', 'https://inference.hetzner.com/v1',
     'eNqLjlYKLE/N0wcRJrrGpk66jsZOSjqGBiYWpuZmOmampsZmOiVFpalgIlYnWskxJ7UgQ9cxpyAjUd8pMzUPCHPSUnUNlXSMzIwMTUxgVFpi'
     'TjFCV1Vipm5+Ubq+u4+vrqmesa5bTmJxBsIeQ2NDA3MjVIvQtGAoRrIgFgCNODmW'),
    ('hopper', 'Hopper', 'openai-completions', 'https://api.withhopper.com/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzO0DU0MDTXTUzKySxJLUosSU1R0jE0MLEwNTeD0yVFpalgIlYHtxH4tMUCACgoJQE='),
    ('hostinger-router', 'Hostinger Router', 'openai-completions', 'https://router.hostinger.com/v1',
     'eNqNzE0KgzAQhuG7ZD0jzY+pPUtwkeqIIalKYzx/VQIiWNpZfLN5eI1hLdEUiTwuquDYBRt7BvymqvKuQT6k4Brmd6J9ajCsCTa1hOOUIpYb'
     '3Q+4qLZ3ot69HHp59K5Q7sVxGGj+Vcy4s89Af9ocVoU+uFbfdG+dTyte2+La1h8iEVr0'),
    ('hpc-ai', 'HPC-AI', 'openai-completions', 'https://api.hpc-ai.com/inference/v1',
     'eNptz0EOhCAMBdC7sAZBRsS7GBdEqxLREsBZzOlHJnGiiat28V9+27bkYyzDMPHJrUwVktBSVI3SNS1fpdCSjsZFoCns0NGWrIhbnDEZyxe7'
     'WrbIQrMeByBUqloIcY4M/moA8BFg4efC3hUbnYnzpU422d3rHqEPmJmQOf/I0MN2XDj5dLykcliJS/h2m9nSHNDbnvfO7AMw9HtkVaF/Hc+s'
     '+wJRB188'),
    ('huawei-maas', 'Huawei Cloud MAAS', 'openai-completions', 'https://api.modelarts-maas.com/openai/v1',
     'eNqNj8EOwiAQRP+F8y5hFwj8S9MDiduaiC0p1u83VpN6wOoeZi9vJjNdp04ipYpc8O404ZBTPSMZCgrIbAc2uue7Lats0kPTdWwY8xW9tjtE'
     'lkxgGFKuOzUXmUqaxhVZGyzLrMCz4xj/wd8tjgyvFvyjxce4L9NaqaSADQfPjdD+AeMIaFI='),
    ('hubris', 'Hubris', 'openai-completions', 'https://api.hubris.pw/v1',
     'eNqd0kEOgyAUBNC7uEYsiNa7GBdIMRoNGIX716olmrjQYQGrl/kDlGUkjWsnO3YqUYP0Hx03sh50nFEeEfZaF2G8+B1u8nrdKnLhWtn1fnHZ'
     'QzdbY7QDoB39DLB/PwbFgeWwGZEJBS0w9saqCZpjeSBbLoVvKhd3P+VTFaodXuCO20dkISzlZ1R9AXqCEaA='),
    ('huggingface', 'Hugging Face', 'openai-completions', 'https://router.huggingface.co/v1',
     'eNqdV9tyozgQ/Zc8uw0SVz/aucy6xmSySTa1Val5kG3ZVhmQF3AmM1+/LUxshAU4yQPgFEfdOn36tHh9vSp4uuBpYf312x0SWMUs31wNiO2G'
     'XuAPfM9z/EGR7Xl5+Tl4vUp4wSCRSx7nVrTPOXyLRZLwDMjQA8eenMAfdw3+kImET9OCxzFfFNb0/vl2Nru9fga3BnSIHdDBisX5CbjkfJdz'
     'vgUmrBt8flLPLyrnO5UzEEpqSziha9u2HvrvXzy11MUFx5vA2KnlSn2Eu/r744T9kSncRY/WbbaWPfn9YQJktra+zSLwhn27KTYi3Yp0nbAF'
     'PvHcmqbbGH8DhUikorMCIl3E+1zIdDy1Zoh5YkgnOMgEExm8zK4+Qjo08EMd+8iW4n2cba0bJvLfjxLrRwPkodq/iYaaQC6QR8fGnhIWx92U'
     '12J1RpmJ//ZiqfZ/FzmovNoWQjJqkp1ImeYbWaByvotEwHfF1UMme6SqChGxd4xSPUHkfMjtBPWoS8MGy71atUnQrdX0TSwFs+5fpjfTMdzz'
     'RBYZatHBHnva77gqMyreRhUTOoHJHfFP65UMdPfs045lW/ix4ymExMdVXDo5U2wr4xSzoC6iShANVfbVrUG8yIuMxchCdHiCGcvWHFwgzzD2'
     'aE8DZnylTAKVbk04S7DONng2UYGdSU+D/SuYTEQkImmpC7zQoV+xH/14uPk6+nHWTZQRimLrBfaIplsvuvs4TYgpnpgnsM5YKgpuVXdwhxTC'
     '+dFACAlGvnuZEVf0vAjlTHD7vuuu7dGMnWGoWZAp1cbuvjYpyiLYIXHOmNThemZDF5U68kq5lX/mmB39OhPrTZEqC3TscupU7apbbqNx2obs'
     'YcBW1TEwFclCrOCZLzapjOVaoAEf/uV0B+wuqh04pIe1c4/tcde2QdED06VAe6RwlhUdBnCNvHZOvLZiwj8xmhh4nqqj5zUKaXRA0wzpnh3X'
     'csMzPmPz3FrIJGHpEhjscOCDja5rUx/mq9LtR1SF88+9oLOWPWXs6J0acuRQ4re3ja81tOkMeV4Wv7Mi2uLHw1t7gLWU6xhtjSOBOG1oOeIm'
     'IIojyHA2aoAc0gcwFBf1pUrj+3b4OaOoxvpppt89hN0t+8i3DENneAO+xKlKfVtpy8fCDogbuN4h2xLVINGDUSd/2qsX8K2931N8fe1RoPZb'
     'Qxh41noeX7Rp4FEzvcaSIOaQx+HaptvSGDKsyXvRyP+AOBJpkK/XKd/6Blx0oI9OrHzcZBwNSPeuzV3rlPao5GBXrOooicc/BKx3Bcg8h5yt'
     '+HrPsiW6zLw5ZFo5w3NoOIFpise7/cLYLQb9KdTHMLwIqrPhd7Ohx6GlfCn9fJJKCBB2p9lQRlshyLEQhs+TRh1IL/0NwGfKdZB4K/dGuZ/B'
     '3QMp3hcWOK8GUM8OTkO0dK92fJX51cC1R76tvW7YrUMvfZO4xzdNrVKex+KYJcyaqSuOh4i98UwstoDmhTULb2tkVHP9EFPXV328u6jq04y3'
     'HTXelZF4vvKDmlKOaG1EYdZ0Xo4ow4GwDUKDfkiLik0a7t1XhvEIVTtzj9+KtXPHyVObDDv4FRPYdYmZ7PJcI+rjNNC6/VDQTyVdHbjC/rzb'
     'l7gEbdg10f202rSS5kVgI2VG9PHbXB1Crjcy3VanfVe151h94D9k/E3wX91fcqaF7lkqYaRaPbhklZ//AyRiHDk='),
    ('humain', 'HUMAIN', 'openai-completions', 'https://api.node.humainaic.com/v1',
     'eNqLjlbKKM1NzMzTzTXWLShKLctMLVfSMTIwsTAw0DE0M7Yw0UlLzClO1SkpKk2N1UFWXZRanJpYlJyB0GYI1GZqboapLxYAslAg8g=='),
    ('impossibl', 'Impossibl', 'openai-completions', 'https://api.impossibl.com/v1',
     'eNqdVttygyAQ/RefJSIXtd/S6QNNiGFEsF7aTL++oLHRRBGTmYjOnLN72D2svr8Huda55FHOS6EEwAcKzpI1FyBFy4MwhiSjaRImlOIkbOuO'
     '95eP8JmYDEQnp9RaNRfdMhEVohSgwHf4uM4I7UWoQqi8ZEdzx5vIPErzHNyiL+TQFVcmfl61gBpRLa9rZrNQaH5hjDK7uBiNlrvwslMbCa4W'
     'XesCkAMNwh4Hx2UGZKq91LoSx+goWXfiRotS3KSx8eFq/F8bX5ZGDZoAcQxTFJ6ZbBwJzuxT8q34Xz9cRfaCDymoZNc8ZXHvQlddAwjIdmQp'
     '2XVjKyvG3eXZ2NfsE20Tnw/qFuAnzquG8yIab8A3eaThjNhlvqlFYlXrDdrMkXQkeDqYepsXT2R4mPfW9tTXvHEQIohSipYbPhNNgG1hEBLo'
     't0kCFFPaif8XAtqu/tRuMZOqIAgghm9AaQVqzsyR7QfUQqX6ECtsN3N5TzuaTLZN8Xw4DMX8+bfgP87TsTa2CEg8e7+j8xgc9Ylfna1cs6Kn'
     'HHJIdwhCHoLmhJe09zUaBg5xx4/3Cop3QIfY26fvaRsXJopuzz4Gx95SoBQ52pW427XuT38x+0q6PW2maP+wm2W/18SO9aEYbxmG5KEkExxg'
     'onZi54MBvfqJiF54RaP722yVcSuQxv+9jKFzchLj4qGQJmpqo2KUJtnDjJ4T/LF6jD10J07MG9sFX0d+/AH5tX4p'),
    ('inception', 'Inception', 'openai-completions', 'https://api.inceptionlabs.ai/v1',
     'eNqLjlbKTS1KLi2q1DVW0jE0AAMdQ2NDA3MjnbTEnOJUnZKi0tRYHYQ6Iz1TJR0jM7BCM1NTYzNc6oDmGVmAVJmC1SKpigUAESAi3A=='),
    ('inceptron', 'Inceptron', 'openai-completions', 'https://api.inceptron.io/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwEz1DXbecxOIMXUMjQxMlHUMDEwtTczM4XVJUmgomYnWIMMLA0JyAEVWJmbr5Ren67j6+uqZ6xhCN'
     'mHrSEnOKcWoipDw3Pz+vOCO/BOhK78zcTF1vIz1zXef8lFQlHSMzoC9NYBSKy7DoMsOtIRYA7kRjkg=='),
    ('inco', 'Inco', 'openai-completions', 'https://api.inco.ai/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzOsEpLLC5R0jE0AAMdYwsTEFVSVJoKJmJ1opXSc3J1TfWMsao3NDY0MDfCqh5DUVpiTjFUVSwAqP8p'
     'Jg=='),
    ('infer', 'Infer by Flow7', 'openai-responses', 'https://infer.flow7.org/v1',
     'eNqllM1ugzAQhN8lZ5aWHxvoq0Q5OGSdWHVtZJtGfftCICqgNuo6SMinTzuemfV+v1NGontptehPCLbrPTDgb9peobU+7JLs9fYlWV6PhxTa'
     'YxJcj4dkA3trDAY6fu4C8LQA4YMTCzSvsqZpHpL4oYyCEgxasxpa1qziCWes4A9m5oNmTZs4c09ovXydnD0jUe+dboU7Eu86xyPFUeOQTh6T'
     'TgYBHfXGM0n1eFsnFiE4LljQvRExWue9oSp19h3KtFpSTXObOB1/C43o34KzUqpWCb3lRuL34hVpDVILf3mmeVmUPZxmz10vm/SCVgFjVq1I'
     'ecSNR5fZQMZty0iOxaXkM2Pk5i7nkbgpFUZKZV0E+j6z1bx/P7bF8Pp0zg4/fiq8LnydtU5B/th6+AYGSzgv'),
    ('inferall', 'InferAll', 'openai-completions', 'https://api.inferall.ai/v1',
     'eNp9jcEOwiAQRP+lZ1a7C1vxW5oeaMRKgltDod9fITHxYJzDzOm9GcdO9nAL7iz+uea0CugTw1ZePsEeAamfwSHNncLeWL4MyuKVVE7Ft5rU'
     'b0MMyyNLkAV0Nei3gAZCYz5zd3H7o4ASc3LAXGnm9t+ikGydL346ADgtPUg='),
    ('inference', 'Inference', 'openai-completions', 'https://api.inference.net/v1',
     'eNqLjlZKz89Pz0nVT0/NzU3UNVbSMTQyNTAw0DExsDTTKSkqTdVJS8wpTo3ViVbKTS1J1M/JSQSp0zPSNU7SzcwrBipJLgHqMoNrAqvHqcuQ'
     'CF2xAMvULrw='),
    ('inferenceapis', 'Inference APIs', 'openai-completions', 'https://api.inferenceapis.com/v1',
     'eNqdkctOwzAQRf8la0/8TOMtD4GqNhIIxCbKwqWmtUjsKHYF4utxIqIo0KgSXtyZxbme8XVZJnutW6/1OyiDb2P/1PcvIqVwVyt/TBAlQmb5'
     'CnEpCCEodCc9SIXK5PFDW9wLT+XEDwdRTknO5vyXMuC6A77fFpCl/B+WP/Cbqv1EN85Zf3QhPmZjGgMbluZw4/Y6QWzFqBBjmc0ojDWF+rxa'
     '458OijgoY4JJOZaZYSG0hcjmKy55Hzp3welabaPp0AZw3gNlZJeMMZxN45fhIt/ooKCuVaPwtlfg8Y9ycg1r6yPzGuD51O3cdAmT05aDVtU3'
     '4jKyLA=='),
    ('inference-coop', 'Inference Cooperative', 'openai-completions', 'https://gateway.inference.coop/v1',
     'eNqFkclyhCAURf+FNU9lcOhvsXpBKk9CCWiATn4/2mrHJCRhAZtz6w70PdEB0c+pfEacI+IIb7JgMFgVXwhl1f1Q3nAmJU3hhvfrSnuSjB8m'
     'Y0vjR2u8Bg7RKWsJrbnkXZfVHGajcQZGsRjNYVptZFe3zePN+pwCwingphCdXHNmzbR1UBfieycmWNVyOigbf9X8Qx/RTvReJEcH1JOdSjVj'
     'SLcIbfVEjpE6duFfw++wRueUBME+2S1RlnYmpqDs9hGwzMQuJ12zjJSVvb6jF0UNjPM/8UfdOcEU48KvFfauPytfPwAXSbf2'),
    ('inferris', 'Inferris', 'openai-completions', 'https://api.inferris.ai/v1',
     'eNqLjlbKzszN1M021jPULSjKV9IxNDCxMDU3g9NpiTnFqTolRaWpsTrRSuk5ubqmesa6aTmJxRkgxWCgY2hsaGBuhF2tEkwWqyKo7Uo6RmZG'
     'hiYmMApJUSwAxJguQA=='),
    ('infersia', 'Infersia', 'openai-completions', 'https://api.infersia.com/v1',
     'eNp9zk0OgjAQBeC7sO7QTlt+PAthUXAIjbQ1UBFvLzESJCRuZmYxX96rqsRZb51Z+HeDUylCN5ipTxgKXWZFzjKpZVmyOD7oM2pWJVei+0R0'
     '49sBs94koMBi5+qiJOZHPlI3UBtt8Lwh4wBTAZnABoxUzU5RoSgk68ww7XaxJji7NnYBZpnmv3WVFBs65J3MfQynmIOI5FvykfcvvT7TbOn5'
     'r1f9BgkiZQ8='),
    ('inferx', 'InferX', 'openai-completions', 'https://model.inferx.net/endpoints/v1',
     'eNp9kEtvgzAQhP8LZ2/kB3a4QqtKvSRtrygHVBawAnYEhvbnF0jKq6g+2LI0O/vNxLEX5mhcAyHzCFecUkoYHQ5xdYvjdSGxd66NdgWwAwUh'
     'I3h5C/6Vp4i3BvEKnQ9ZmTSF95BN8iwpm1n//oVGHBTw4+zNfJ8oKYVaW1e6stBx+cdxpfo1HGBDEUF2C8BYcIU2V23yCX6xYCTam12G3QHK'
     'saoS8EGwCLQbNk34gh9VsAMGTzbFGk747R7uUs1x79WscTYT2yx0ZttMP2PXuDopgQPjfZhX03/bTwdcMg7aOB/C1tkP25q0r5QHY6P3Z2l1'
     '+QGy8aCd'),
    ('io-net', 'IO.NET', 'openai-completions', 'https://api.intelligence.io.solutions/api/v1',
     'eNp1kctugzAQRf+FtScY2zyybPpSlFD1kR3Kwg1TYgE2AreN+vU1IQpVSlgMI3nm3nPtLPNqY3S3N1Yqf6VqBSsGm73SpdKFRziLo4QIOo/I'
     'h6w6JLb9xC3JvB+pwLSF/7hOQcwijzDaf1OjEwZL3bnTnQU6p+GEy7H2uy/fqP2+cHjCg4WELuCGL84CzjdigRCTy6ZB7UyLxoLpOggYffdI'
     'wAMasynOi/HjdCSuhFpqi9WJ7Nbk2IIY2MIRDpS2Amp1wBxk66xpdKF2Rs0Rmw6xBAdw5/q3vn8NgIYscYssuXa3aCVUlaylv+4rCEjlF7Zq'
     'V0IQL1zm5H7keXh2YoKPD9XLjBD/xPiMQ0z/3vaJ5PS7CFErNyYrFyEdOvdmtRntmaDxVJhBYPsLu1PJQQ=='),
    ('isoquant', 'Isoquant', 'openai-completions', 'https://api.isoquant.ai/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzO0DU0MDTXTUssLlHSMTQwsTA1N9OxNDE2N7TQKSkqTQUTsTrRSuk5ubqmesYQTQilhsaGBuZGSEpj'
     'ATVTHk8='),
    ('iteracompute', 'IteraCompute', 'openai-completions', 'https://api.iteracompute.com/v1',
     'eNqVkUtygzAQRO/CmgFGP5SzUF4oIAyFkDCCJJXTBxw7Mf6AzUKjRTf91JNlQaF157Vu4vMFPliEUBrlK8AE0yDEhEmeipC+UYIiHPpRH49d'
     'mAV73da2jn8HMFD93tl/i+CcXjmUHaredXUe50aNhYZK1c0IHPhsO34hEjmPhc912qopqRtATIDemVnPH+pvcryzVg+vBYEZrXoxx3Wj305Z'
     '6/2m8lIZv249LSxJKW64F89Tfug33rfcMI3kNeMzOy7Vu9FTKbheyjfMZKYFHtHrGKSYpGSpP3xqG8/HHax7+sv/3yifKLnrHSQS6UbFC6xW'
     'fa1Dtc5ZX7lhQmvqtobmEu001w0kSiF3hQ5CIggydh5Lqnl/E0x8mtBe5HDCiJSbMeIvAQWVbFPPH+p3P4MNXVY='),
    ('jalapeno', 'Jalapeno Cloud', 'openai-completions', 'https://api.jalapeno-cloud.ai/v1',
     'eNqNkUsLwjAQhP9LzknZbLJJPFpFDxpQBC+lh4IRi098oD/fammtRdTL7uVjdmY2Sdgo3+ZipBiXoB1ZU+/z8RKeI+UJG469oAgblJJgkS+z'
     'zelFlVoYWdHbLwLjaKUywNGg1Ppd0Oe73Gc34YvLhBqdq9Yb1g/hMAthLeZaDDbZafVyoJwGgJaDJj857n/QZSpZGAW0hJ9DTa9hpyISEjEW'
     'XQkxqwIZItXqqYIVFaz6C0X7n2LHPs5/h6sHUA1JB4jN7tM7tfCJXA=='),
    ('jiekou', 'Jiekou.AI', 'openai-completions', 'https://api.jiekou.ai/openai',
     'eNqNVUmWqzAMvAtrFDwynCWvF+60Q/wIdhpIOu+f/tuYOc7Awt6opFKVJfb76HAW1x8J5nJtgUEaxRj1X4xJ7q6uucr++Ir30e+f1Ik7KBzM'
     'j2xAy3sXxSQlmLE45Zym8VGcW+lPB6mN0e3JdEIllaoVVGTHJ8RwrWr8EwpMUybluQa2y+B4Fu3JIhDJOBlZ+SIjpGxMZcmjDBU2kKcuIscF'
     '8YlnKkqrWtyT4Yaa7LBLzHLXLsUoI5vEGy4zi1BwKV1ioJ4xXBp5U/LPCcpynqWDPKte70qY2qpSm8QdcCNTu16ZcKFLB3xHegvuUcye+zVE'
     'fhJj+ZqXceuHwsFKwTFGvYI9KNDfYAyGo2g7aKRojVa6HCEopuiRzwqjjX6Dm+z1jeCPZcGfxPhs4Jz9RJ2TUNV1lgct5WHhGivhSUaepbYS'
     'aNlNuVFBile5H+cOUIHm0bPcKCfbaV0MuBttyNE3CPoN3UnpqnfAu7wc9cByWGGVbm3IoQthZ/Oc605rbzue5rhfRy/Hkt/GzDilOQtJrIU2'
     '791+7/KmcDTOZ5FTxJ7LQSi3UhAy6wjWwGyCB6f8YdcyLyhfKvpq8wYJjNANgV64t5t7UXgEBl/RsGAtcFq12D6Hav65sICrhk7v2YcttP/6'
     'D5Lq+wg='),
    ('joingonka', 'JoinGonka', 'openai-completions', 'https://gate.joingonka.ai/v1',
     'eNqLjlaqSszUzS9K13f38dU11TPWdctJLM5Q0jG2NAACHQtDSyOdtMSc4lSdkqLS1FidaKWU1NSC4tTUbN3ETH0XIDsYxA4zgWjUNTA3NgTq'
     'tgDrNjYyN7NA0+6bmZfpm1jh6KkPZen6GumZK+kYWmC1MBYAm3cwug=='),
    ('jzstoken', 'JZSTOKEN', 'openai-completions', 'https://jzstoken.com/api/v1',
     'eNqVk8tyhCAQRf/FtU3x1n+xZkFlGMfyGcBJPj8wakaTChgW9OZcuy99raqsnhxIRMBpY1SWEyywPzmhZSjOzPp5XfIqa5u+gZZ5eDJjQHkp'
     'CvldD+xV68lq3cKDe/7WKXsHgkkRZM+Ts5KHclOdfcm2aezYxWd569R81Z4bBu1AIPH6cAQfp9mm4dqMLXDkZxULtJYjFCYFZV3q1equ9y3Z'
     'riUjuKA/jL9/6IGhEnr1+Yv820ncx7qvxKaCEYHkmQBs6H+3c343HMo4vMvVkqpEoPb8mtpE/NZ4pH4DimSWU0kJ51uJuCpOPcFdNe3saQEU'
     'U+EFxLdYVJIfRZcvK8cQiQ=='),
    ('keln', 'Keln', 'openai-completions', 'https://api.keln.ai/v1',
     'eNqFUstywyAM/JecrZinzb94csATTBgbcIGknXx9cevGJe7jInTYRbtadd3hrNQclRpBmvrR39gRwzDJeAFMMDtUGDHB26aigiGEqhSu6qOc'
     'qu7w8qpcvRQGlPcgab/hSZPprMRLK+/ewWBDrYL2GxhTjFpSDXKKG/ouDfigaz1Z4Ee2QxdfW+9dvPiUvYzGGhhp9jGH7zPWt6QZZ6x8y6y1'
     'A0u/FrBROWFEiCd5/64P4fbv9ZUG6fPUn2z+MnRxCkhguhtYanY3czaydsr6FHISFK5TChI4Rzk+znN+a26YiD1de68nVWtlrYScOe7BpAeF'
     'krYRpVw/K5eV6jmBjzFfFFou5NPXPvPTO/i7yAk='),
    ('kenari', 'Kenari', 'openai-completions', 'https://kenari.id/v1',
     'eNqVVsGWoyAQ/Jec0+8piJr9lXlzwISoLwoO6MzO3y8oJqIG3DmMl6LSXV1d8PFxqn4TiOHeUFWdznGU5CRLzykhOD33cmDjv8/zx+lRtzU8'
     'MKA1dv466JK1Na+hYk09tF7eG2OdYuwB3886IEZxAneqenNy/DvjPDGfO21U+OzmmFtb10MKGDS/pAZKRmiM8g20HRQD1hZMav741QdBCcpz'
     'F/v1w3gCmBRAcQEDvzKuhGS3hVI4jjLknlKioRJGsRIgf+6SsdNMb/Fuzwba0r/QLrpEqW46cYmZLIUuOtr8vEtXNi0QWHDtFWlBQIum7pmk'
     '/dSVc2BFy2xLnAnunf80DXRkGjNUa3Y6X9BbnLF02NDPEqvfmxQl48fQVyqLQEuOayK/a3StB+SJQcsekmfe0Bg6KdazcnfVHZZzMLDYT/vh'
     'ZWpMTtjrb3dFozjzr+io4I/gt5eEUXa5ZLvuvDZ0uDGoaP0YtE3JwppvTRRPJvLJaWmV4Jz1Yd62bgV8I83tirhT8Au6jtL33YluUEebawZ+'
     'aJOCEpRSPLTl9bCInfD02eE6Gqaqo/Kh5ccBiRwsXAXvZV0MvZCH8gyvrbn3GyawMeRHoJY1FHqTXKlXLs5a0UvBdY0Emrqsel7z0ga/DXL7'
     'WQX/UhL0H5K4B/26z5roFQ80u1zsaa2jDMeBC9sxs9/KNpRC74zOrOYRK1vggd2Ypki8U1yFw5FWEGR6aLfNlPd47zq9WYh24aSh0dsHhET6'
     '8UFIsTnnTmEacgZdMyi/719p77/FlnNNID9cN6dcgGj1xYqj6d0kGdWiLjaCpIYg8HC0ketx3jyD9Ij8to8slPhWHDQiL2kahd5sxgOV3nnV'
     'MXMtIy3pu/1aqKSGztyDyEgUo8IfE64zxzTy3hg62XSn0wrPmkcoI+h9vmrSb+eARWKUpfl27YRSY/FP3D6xRQaBbW2umkZvs3HPy5ebeX7+'
     'A9zzwSc='),
    ('kilo', 'Kilo Gateway', 'openai-completions', 'https://api.kilo.ai/api/gateway',
     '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'),
    ('kimchi', 'Kimchi Inference', 'openai-completions', 'https://llm.kimchi.dev/openai/v1',
     'eNp9kMEKgzAMht+l50ZMG7XvIjt0LLpSq8XOscefCsOpYA7J5ePPl9S1eDDHxOzhTRlC09n0BFRIQmK+ltSGlvEaJ17bTdaCx3YAzPKFIlNU'
     'pUSNeaVkY7u0Yd4FB17PwXEcTuwuMbjeBfuBoH8am0GhSBlz4KfEkKIdPQyRe2giXS9ouwBFpo/ZF+gJ2h/XcggWCDTehVTl/DOSWlXlv+jt'
     'C3f4ZX4='),
    ('kimi-code-plan-global', 'Kimi For Coding (kimi.ai)', 'openai-completions', 'https://api.kimi.ai/coding/v1',
     'eNqLjlbKNtYz0k3LSSzOUNIxNDCxMDU3g9MlRaWpYCJWB6zQULegKJ9IZboZmekZxQWpqSmENGTmZuqm5RfpJuenZOalI1QbG5mbWeBVi2yH'
     'kZmRoYkJhqZYACs3Q/4='),
    ('kimi-code-plan-cn', 'Kimi For Coding (kimi.com)', 'openai-completions', 'https://api.kimi.com/coding/v1',
     'eNqLjlbKNtYz0k3LSSzOUNIxNDCxMDU3g9MlRaWpYCJWB6zQULegKJ9IZboZmekZxQWpqSmENGTmZuqm5RfpJuenZOalI1QbG5mbWeBVi2yH'
     'kZmRoYkJhqZYACs3Q/4='),
    ('kitani', 'Kitani', 'openai-completions', 'https://api.kitani.ai/v1',
     'eNqNjUsOwyAMBe/CGpfg0DY5C8rCqVxkCYPUkPv3g9Rdqm5GbzNvYjSp1pTZJVYlCOBxBWnGTn5GG4b5Yu+UN+5cbDQqW3tQJnEqpW+YVsCz'
     'x18WN4KcScl9COPJvzUpr4f99m+w5wpr/ZqAYbge6csTiERIJw=='),
    ('klavo', 'Klavo AI', 'openai-completions', 'https://api.klavo.ru/v1',
     'eNqNkM1uwjAQhN8lZ2/iXcc/PEvEwVFNazWOA6Y04unBKYgAKcKH9R5m9M1s0xTB9z7Ysbr8EESJsOls+ioY8ukxSTUZw/a7HzeNNWuKD+eG'
     '5Nx3dV3gUF+dgBx1ttdGasWUlELdu0dvY/BnaIhwoFLBsIs3Awrkmt7nvUQdwfrqswsgS/EoXwLN9U/Kje3STbr9dX2VhygNkG6ni2FOsJBj'
     'qcDlXFwLnKHI5KP/i1IgZAtWnHHEDa6ITeNeHwfX5x7DHmJKgMRzur8SiHql6rlhfQIIZ5xK'),
    ('klokintegration', 'klokintegration.se', 'openai-completions', 'https://api-gw.klok.ipaas.se/proxy/kloker-key/v1',
     'eNqLjlbyzsnPTi3S9cwrSU0vSizJzM/TdUktS83JL0gtUtIxMgABHVMwmZaYU5wKIWN1sOp0LErOyCxJTS4hRiceNbEAFsIwzQ=='),
    ('korouter', 'KoRouter', 'openai-completions', 'https://korouter.ai/v1',
     'eNqVkssOgyAQRf/FtWNEBf0X44LWsRrwEYF+f9E+TGotyGJmczLcO3PLMrhNGlhEQI0yCElMY/tCkhRL07PBtVRhGVwlNzVabhhQAwW64LEL'
     'Hyej3PAqwi2hRpwUooB7ZhU3kqt2m5sW2cFcrvTMvcw1/CIRaEQccmVvofRbAUlJnCc/0R3UcKkOlvX/b9H1HYh1YFbQnH36zjiNGGicXdbf'
     '6NkAeJ3/tVD/qGRQnIHzMzDzglveCWNpKzp5wmwL1nq2qnoAIx3spg=='),
    ('kosmik', 'Kosmik Compute', 'openai-completions', 'https://api.koscompute.com/v1',
     'eNqLjlYqLE/N0wcRxnoWukbmSUo6RmZGhiYmOobGhgbmRjolRaWpYCI2FgA6NA18'),
    ('kuae-cloud-coding-plan', 'KUAE Cloud Coding Plan', 'openai-completions', 'https://coding-plan-endpoint.kuaecloud.net/v1',
     'eNqLjlZy9/HVNdEzV9IxMjAyNzXSMTQ2NDA30klLzClO1SkpKk2NjQUAsP4KNg=='),
    ('kunavo', 'Kunavo', 'openai-completions', 'https://api.kunavo.com/v1',
     'eNqVkssOwiAQRf+layYBAth/abpApWokpeHx/y0Bo3bDwIbNyeXcGaZpeGwRFHDQIXo9EEYlPQ5hfMzXom0wJPpkZvJlg7MN8mZ1uhtY9NUa'
     'kMAzTn/xDJ5yGUTjmw41+alf73QkS1wy2ji4dTWxHVxxt6WAtWg7FA6zidN8WYdsW1WiZTPZsbTPcFG2tRu+mYAR003iXGvkBfV+LSZA9eji'
     '4PLTRfbmBVbin513P9MVdQ=='),
    ('lithosai', 'LithosAI', 'openai-completions', 'https://api.lithosai.cloud/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwEz1DXbecxOIMJR1DAxMLU3MzHWNLYyNDM52SotJUMBGrQ1CzbmlOSVEiZUakJRaX4DehKjFTN78o'
     'Xd/dx1fXVM8Yu9WGxoYG5kZEaCRJC4bitMScYqjqWABQOmj5'),
    ('llmgateway-providers', 'LLM Gateway', 'openai-completions', 'https://api.llmgateway.io/v1',
     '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'
     'aqL7'),
    ('llmtr', 'LLMTR', 'openai-completions', 'https://llmtr.com/v1',
     'eNqVk9t2gjAQRf+FZ8ZAws1vcfkw0IhZJoC52H5+A4oSS63lYYYs9sw5yYTdLlLOcGilUIprYEkNVkdxytKkpHOy2vEp7ONd5AZjseXE9BI1'
     'DLrPojinGa2qGT+gNA9ecYtkEjED6hOkGwpN31ktamf7USvJqrwsVsXsUXQn0bUKG//GDfFL6ddgFEoZxbSgaZbN6a3Sl0UGT9ghObjWgZNW'
     '42hveu454M+fvCNjYJsSBunMgl/ZzgIv4CDRHB98keesCPGWK4WQvRxH0DJ0sNJxQef/pNm2rAHTsvYHmBd/VsBF3gRuNKNlUYX04GopGhQE'
     'B66tM1DVIDrjPzc2urWv0u18o6a4Wlcm7xXe7T0f/tVceHEXe2n6D/9zrA7sSUEJ7wIlufRfY77eU5BoufHOGL2KjfFXa+FYfjjbfwNzkSkH'),
    ('logits', 'Logits', 'openai-completions', 'https://api.logits.com/v1',
     'eNqLjlbKzc/PK87IL0nM1M/OzM3UzTbWM9QtKMpX0jE0MLEwNTeD0yVFpalgIlYnWiklNbWgODU1Wx/G0C0zAWpMy0kszkBoNbY0NjJE1hkL'
     'AB8XI7A='),
    ('longcat', 'LongCat', 'openai-completions', 'https://api.longcat.chat/openai',
     'eNqLjlbyyc9Ld04s0TXSM1XSMTQwsTA1N9MxMjMyNDHRKSkqTQUTsTrICg0QCg2NDQ3MjXTSEnOKsak003XLSSzO0A0oSi3LTC3HY0EsAKwx'
     'KCU='),
    ('lowrouter', 'LowRouter', 'openai-completions', 'https://api.lowrouter.ai/v1',
     'eNqlltuSoyAURf8lz2LkKvMtXf1AIjHUIFigMzV/P9Camda0EelUJeTB5bnsfY6+vZ3EONhza22r5bmVnTIKEGCkNacCVoTTmhWMUsyKwY3y'
     '4+e92KDufxpnW5lBXoW7pES0vTRCndt+AKyEYJDOiUjRKnwKiHg8njFhhruzvbqer1qMjQR3oX6OgJY0wtVreBXTW50T0Vtj5JAREujRpNS4'
     'YDKTtP3oc1IUfkjSYSk7Ljm4aeHv+7o/ZXoTFy1DqjAh1Y0yE8h1vnTKF2g1yKMmxyVLrfZTb2mgUl2+wtI8sIISzbZp7xw5Zi2zlSQlT2A7'
     'FU2qQ63zP9DJRo1dlPVUIIYgIY9jp000e7ZIWR+bLVoSEO1zKsjh+nwntAaIVTjUR1nE5mMvZMYoQ9A7G77yl5K/MwZ6NhAp2Td8wI7P9DzR'
     'yYkvGoWOyWJmYSC5AEQh+tJ2N6H9axxn0ROrhWvld4Lz5OBbIsVpm5rGyK4ZrffAi5tsR+EagKpLUAjDqkaP4yNmIg7T+I23hYOZU2CEsfsG'
     '+YwcuzpxMazaAbOamAb9N8zVNnIyDKJVXM9Tdhz+eIBLsyynEh180s7JWvxPoGkNvO4GCUtramG4fx3vj1HN+FdeXlIHAfuIMvUAMszJLrN/'
     '+dZwh+1NEUGcPz/N3v8Cope8Og=='),
    ('lucidquery', 'LucidQuery', 'openai-completions', 'https://api.lucidquery.com/v1',
     'eNqLjlbKKU3OTCksTS2q1E1Mz9Q1MNRNK8rPK8lMLVLSMTYAAR1DIzBVUlSaCiZidbBpKy7PTCshVk9eakVpsW5yfgrIGiNTsFozMJmWmFOM'
     'piUvvyxRtyjNUNfQwCBJCWa0BZrqWABPMEBp'),
    ('lyceum', 'Lyceum', 'openai-completions', 'https://api.lyceum.technology/openai/v1',
     'eNqNkUsSgjAQRO+SdSaQH9GzUC6iRklBCAJ+ytOLFpSCGNnMZPF60j2TpmhvTNUYk0fDAy6CUDgUusmAMioQprFYSZVgymmsGG7rs3mVDU7R'
     'HbSNjoUDSf6QzvuyyXzb8bl1FnLefVPV/q1KpOTJRGRL6/Qt6js4PngLykKhwi7D64ipWrwOvsDnJz4FD7po3uTpasroWThZAVNbhFnSHUfM'
     'TR2zRLSg13KqGI+fi92HjhWnYW9fl2VEwc7vzU+Tmwellb69'),
    ('mallard', 'Mallard AI', 'openai-completions', 'https://api.mallardai.co.uk/v1',
     'eNqLjlYqLE/N0wcRxnpmusamSbqJxklKOkZmRoYmJjpGxqaWRpY6JUWlqWAiNhYAdEYOrA=='),
    ('meganova', 'Meganova', 'openai-completions', 'https://api.meganova.ai/v1',
     'eNqdk1FvgjAQx78Lzz0o11LwUbNlMcqyxcUX40OzddpYwAhmZp9+LWAEx+YyHu7uof/73+9aVivv+UPlgQvMj+DJHEuPhLT+iIgiJkh1OKo6'
     'rMnK+5QaisMmeJinEHkEKcYRkpCFNEbyLk15OZrqXKfyNJ4GbQUp+rWGJ7b5oCYrirzcFpXUwUxnGmaNQmDI+Tn15hk0CS3CSAiaDJt0Gbgf'
     '/07xptS+VGoHdqQ7Wy9cvWQ+Wg/B3Zba1MjqOEwCL1ud73S+uQb6oyHcn/Y3TPtk4n9k4Q2Ty4MBZNEExogTmOal7ftaAUY0rgGdsk3Xq9H2'
     'rDTWNm0qWGTSGHCMyPu9LAPDWCQkCUfYXP33QewjgeUcWGcOx8AS3sa+7gdwoAx5q6PndD26qiQYIzMZzF20MzOIac+32XVjfJP8UWVFB5i7'
     '5bUdmr+v22H9BfOrGiY='),
    ('melious', 'Melious', 'openai-completions', 'https://api.melious.ai/v1',
     'eNqVkM0OgjAQhN+l57bp9pd3IRyILEpaAgHx+W0JaJBq4h52Lt/sTqYsSYM4zoiePTQH1oZ6vjGQoAkFsQ5VhU5ynxZcV0W/uAS4v12/DdfQ'
     'M8PVJwoKhJNZ9AS1dZizCbbUwik4hTiafNd3zEvu2GVokFBpYz96l0OKHbWRMjad2iRDqdjBOA3puS6Msy99s9UToUB3Qw=='),
    ('meta', 'Meta', 'openai-responses', 'https://api.meta.ai/v1',
     'eNqLjlbKLS1O1U3NTUot0jXUM1TSMTQwsTA1N9MxNTIxsrDQKSkqTQUTsTpoag2IUFtckFiUDVRrjFBraGxoYG6ER60RCWoNiVBbnp+Xgu5g'
     'DMWxAC1QTUo='),
    ('minimax', 'MiniMax (minimax.io)', 'anthropic-messages', 'https://api.minimax.io/anthropic',
     'eNqLjlZySU0tCE5NzdZ1y0kszlDSMTQAAx1jS2MjQzOdkqLSVDARqxOt5JuZl+mbWKHra6LrkZmeUVyQmpqC0GFkZmRoYoJLB5HqjPUM0V1i'
     'amRiZGGBSz0edbEAkFdAzQ=='),
    ('minimax-cn-coding-plan', 'MiniMax Token Plan (minimax.cn)', 'anthropic-messages', 'https://api.minimax.cn/anthropic',
     'eNqLjlZySU0tCE5NzdZ1y0kszlDSMTQAAx1jS2MjQzOdkqLSVDARqxOt5JuZl+mbWKHra4JQZ2RmZGhigkOdsZ4hurmmRiZGFhZI6mMBFaQm'
     'jA=='),
    ('minimax-coding-plan', 'MiniMax Token Plan (minimax.io)', 'anthropic-messages', 'https://api.minimax.io/anthropic',
     'eNqLjlZySU0tCE5NzdZ1y0kszlDSMTQAAx1jS2MjQzOdkqLSVDARqxOt5JuZl+mbWKHra4JQZ2RmZGhigkOdsZ4hurmmRiZGFhZI6mMBFaQm'
     'jA=='),
    ('mixlayer', 'Mixlayer', 'openai-completions', 'https://models.mixlayer.ai/v1',
     'eNqLjlYqLE/N0wcRxnqmusamSbqJxklKOkZmRoYmJjAqLTGnOFWnpKg0NVYHTYehkRFQi6EBKXosSVFsZE6KamNLc5Bz8OqJBQAS7Ua6'),
    ('moark', 'Moark', 'openai-completions', 'https://moark.com/v1',
     'eNqFkN0KgkAQhd9lr3cW998HiLqwhSLoRrwQGmnRLLS/x88V0hShuTk33zlzZtKUbLYONJOE8qgfyiWPrKBFXrVI780DM5qSE+KtRSzhqaCo'
     '8vYMkZV8NMlYBZmaSn/xUPbRKtbWDBqAgdq/sJbMwDrEjolGazkjV12JQyhxVHN6cf8vv2uuf+gktE0EM4QKI7hSX5l0cL72Ln+DE8x2YHfQ'
     '4suyD7kNYcE='),
    ('modal', 'Modal', 'openai-completions', 'https://inference.us-west.modal.direct/v1',
     'eNqVkU1vwjAMhv8L57ohHy3dEYSYJujGBOoFcYhWQ6O2SdWUbdqvX1qmlQq0jxzsN5Ifv5a9241KY7TNTCMVWapSwZL7FNa1GXl0LKJgEn7n'
     'pj5hF/aew7CRUJoUC0vik0XYVLLO4alCDRENZzAVbHbRg9PxhA1bpIiVRczBWc+d3rQ6Ec5+UUibtXD3PB6JNg1g/apSJcn9KobA52cCHpPF'
     'WvTcLdMPqcDUxyH4L+Sq+CAL21c/v6EmbeB+BMwXW5jeBd0m6B+hWL5DsoJtpnSu9PHn4a7P98vhmq+2pXxxCi150Hnh/v3yzhALGRXigt1/'
     'AgUKpI4='),
    ('model-oracle-ai', 'Model Oracle AI', 'openai-completions', 'https://api.modeloracle.com/api/v1',
     'eNqNkEEOgyAQRe/CGgwgCHcxLmgdrRGRiPT8VTSpTVotC2bzMv+/KUt0tybWQMLoHMxEIsxoephxvY55ipC+CpfIxHk8J1o7EJnxA5Qzqjhu'
     'jA1vag9tzM3CVebOjj4GIjJ9DtcAPgD05CmInw5dcy3W8Vmj9YtxlvLlb6MECTJ0rkNY0EvQGTf+A57H7toP0/Vx8V5K8m1jIb4vvIwUGdsl'
     'GBVKqgLnXBV6A9NhDuQJVL0AUNSgew=='),
    ('modelis', 'Modelis', 'openai-completions', 'https://modelishub.com/v1',
     'eNqVjssOgjAURP+l616k9EH/hbCoclFiKYVS9fMVQoJG0TiLmc3J5BQFOVgTK4Ta7C2CJJSlcyjL9DTjEHGukhakv6LbTcWTHLyN4QnnLM2z'
     'V3y57nwMIED/8d2a29t1bWxY8QrRB8QzXATU1oTTynMtptnm/dD9oBfz0DmH48NdfXc/Ytu4BrJEri5Cy1xRJSVXm/Ai8hkt75S9ef0='),
    ('modelscope', 'ModelScope', 'openai-completions', 'https://api-inference.modelscope.cn/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwEz1DXbecxOIMXUMjQxMlHUMDEwtTczMdY0tjI0MznZKi0lQwEasTrRRYnpqnDyJMdI1NnXQdjZ1A'
     '6sFAx8gMqN0EVT1BGw0MzYm00VjPAqrJL7WiBGGtobGhgbkRHk1G5k54VMcCAABAUVQ='),
    ('modular', 'Modular', 'openai-completions', 'https://api.modular.com/v1',
     'eNptkE1vwjAMhv9LznHz4fTjCpo2VVo57lJxCKoJEU2ztYWh/fpR1IoxcbF9eB/79VvXrPKdr+xlVYp5ggoTBa+tHQ6MK2mKNEWeaqOLgo/9'
     'iW5ly2vWEH0OREexDHA2V3I/kaCkymc8zzgWRkr5iH99UyemgkkBOt8xrjOt0HCFSub6UfxjPcTeCdcGSBOcN2dyEe9tO9zV3dk33orNR/lS'
     'rmBDIY597ACTFN69O4yd7xygXMMK18uP+nbemH+rAo0WQmyoHUR1GgjeWh8C9RPOluvPHIdrmsFexNwh4D2OZ2m6GF1LwlEIFgyg2oEf2WIK'
     'dZ79Bba/WGGElQ=='),
    ('moneo', 'Moneo', 'openai-completions', 'https://api.moneo.one/v1',
     'eNqFkElygzAQRe/CWu0SmiC5AyegvJCg7ahA8iAcJzl9hESc2EUSFurN/4/X3bbFB2gL+9GBBA67UYeXgpQ0faTkJa0Y2ekxIJnOF9ySttgf'
     'p5hVMF68jlFWp2Qec+Y7OEM37PmKpiBshZjeOTlYZ2Fgmwq6Q49LQaq5sIw7cI94DIgDvIpsnBtf1rwW83iwRuc0COClueNzVqk64286jfW2'
     '0W/QRKMF/VT/bp8PIsDF2p8HMe8T9tp3CNG+BwY07fvYWcEfQoCSUfNP9HRFzxPzDKKmBjSXBqwP0aCbbjsrKbla77JYWFZefqTiOX/ecvsJ'
     'VHSkuw=='),
    ('moonshotai', 'Moonshot AI', 'openai-completions', 'https://api.moonshot.ai/v1',
     'eNqLjlbKzszN1M021jPSTctJLM5Q0jE0MLEwNTeD0yVFpalgIlYHodpQt6AoXzcjMz2juCA1NYUUXcSpxacqFgBCqTVs'),
    ('morph', 'Morph', 'openai-completions', 'https://api.morphllm.com/v1',
     'eNqVkEEOwiAQRe/SdUkYGMS7NF1AhLYpWIVWr2+q0TQWI2xmNu9P3vymqfwULj05xRuCdSr2BBhgVQPFo5CHz57DYp6jrd+Z692ckXChieJ6'
     'k+BAJUsFTOimHWeVi99g57zIcxgHP4wcstjtjxRkYSYLX8V5IU4kot7jqV5Wmx/XU/irHGJVnAvKzDZn/83bB9AhtIo='),
    ('munito', 'Munito AI', 'openai-completions', 'https://api.munito.ai/inference/v1',
     'eNqLjlZKSU0tKE5NzdZNzNSHs8tM9Ax103ISizN0DY0MTZR0DA1MLEzNzXQsTYzNDS10SopKU8FErE60Um5pXmZJPnbNBobmuolJOZklqUWJ'
     'JakpeAyKBQAszivZ'),
    ('munito-eu', 'Munito AI (EU)', 'openai-completions', 'https://api.eu.munito.ai/inference/v1',
     'eNqLjlZKSU0tKE5NzdZNzNSHs8tM9Ax103ISizN0DY0MTZR0DA1MLEzNzXQsTYzNDS10SopKU8FErE60Um5pXmZJPnbNBobmuolJOZklqUWJ'
     'JakpeAyKBQAszivZ'),
    ('nan', 'NaN', 'openai-completions', 'https://api.nan.builders/v1',
     'eNqN0M0OgjAMB/B32Xlb2LqVvQvxsMTxEaggKOrbGwiIUw70sF5++a9tlrHyZRhXiXE2RY7WAvJbfw/zc+IZqyuqRA1Sia5vN7n2yJ5D6IYQ'
     'ajEakTd+KCc/FwdnphZxqqgVo5a44SUcVJLqGBcNWQm/sXvy+ggXkO546F9c7pthf6vlBtFOsV5/J/88MiYyrlErY/ZuXwQibz4CdIruS5ze'
     'dv+Auw=='),
    ('nano-gpt', 'NanoGPT', 'openai-completions', 'https://nano-gpt.com/api/v1',
     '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'),
    ('nearai', 'NEAR AI Cloud', 'openai-completions', 'https://cloud-api.near.ai/v1',
     'eNqtVkuPmzAQ/i85Zwh+Qo+NqpUq7WGrSntZ7cGbOIAAG/Ho69fXBkoWsgGMygE4zOObb74Z++VlJ1Qdl7pITodTJpqzhEorJWtgwHd75LfP'
     'HuHQfuqyke3rdf+Boy6aatkt0jrK5CGSeaISiGWWNLn1oCEL+J4zRvjY4SxlUUmZgkgOX8z/d/v/TD0ED5moYkAYURBvWVLLUtTyfA1GQmrT'
     'X0RWXcPlWqsq1rWJliZ5AikxkYpSj0MQHPDQ//cZR1gDaAGELqQy3lFRA/cIiKouhXVhK2mjoKRWs7SNUuA1KSYelc7cIMW/z6WO5DysqdNJ'
     'lG8LldwI7WJaJY3S8LzSvv2U6mBfxAsBB8dxhzE3baJdhx0F56PgPwhuncgOA5ofFsFlQHCtvc/qXMNNhDGCG9pjkaSNoZ3N0z6SEVqW0f0F'
     '5JAIskY5yHsDqn67LWD6ZQmPSp0C9QzBrLPsP/fhOC8AK+lWC9smB81X8aetIsuBmeU0pOntCfIDfN/+xnKsqulQDoP4Udz3bPIpmwtq7frl'
     'chYRj/XzZUd77XJlHgezCByWq/VY1N/Eflned8fI8RTvJbLl7KcQuvGNNvHN5ol4pzAOhB3hMznCw1M4KC1En/Aq9VAIVm8g5lGwVe32dLW9'
     'Eko72G/rP912j2vd8EpoeH0VaNb0zplDrR57MJzOdByeH4H4Xcu/KrNUm1NtqufmgOva3vq1vb/VI940//ZM7Rpv7IP2FnC9UgyZxg4ztq9/'
     'ATvGgDM='),
    ('nebius', 'Nebius Token Factory', 'openai-completions', 'https://api.tokenfactory.nebius.com/v1',
     'eNqNVF2P2jAQ/C88Z4k/EpI+gk5t0QFqi8oLOp0MLMEitqPYtFV/fZ2QO8hxh5sHZ6Ps7M6Ox16vBzvEyiIeQcj4wcfLJl4lQwqfS2EPQBlN'
     'BhElSZ5mo4jnCSEkcvUJ2+UpWg/+CgmmLuIvszmkw6tkyinJWLQXpb1ku4PUR6kLJbY+QhtP9bH038BgqURZXsG7d6+ZMkbbg3Ge7aNUEh65'
     'Z/qtNgHYXGo5F3/G07iLYM5fRgxAgwIRmsFeWHdfpf8pc7+C/iV3UsQLVMbVRgMfprA8VVjDahZSDZ0AZXZY2lidLIKtRH0EU6EOIGvcl7h1'
     '0uh4g0IFNrdvBX7Rl7XjdJheg++/UcfNwoc5sGzSZLfPu9lvGgTofKB54xcgOeU3evfhN4I/pzCTxcFp79db3frgW6NedMgDZ4gF5rohBj9L'
     'VwtIU7IBkaabELn3jkMI0zXVl6a2NR9lTVPKfFM28pdFEnGWjfIPKK+mD9MxXDFfCG2AkwmM+eS1Qvfql1iYk/2BFkW9PcRfsVZoIYGEpI1n'
     'zjLl9NNbrRqP+z0oKgfG2pbtvfSLHV9IwVRb/3frgKUke6V4hW3XBlwYU5QYF6iU8KOxbAOyuRZaR58R7a6fAU//AKKXpQQ='),
    ('neosmith', 'NeoSmith', 'openai-responses', 'https://router.neosmith.ai/v1',
     'eNqLjlbKS80vzs0sydDLzCtJzcnJTE/NK9HNTUwtLinKV9IxNAADHUMjCxBVUlSaCiZidZB0Ahk5mSWpSjqmhkYgVWYmuNUi21JAtA3IupIS'
     'izOT8eiLBQBxvUV5'),
    ('neuralwatt', 'Neuralwatt', 'openai-completions', 'https://api.neuralwatt.com/v1',
     'eNqVkMsOgyAQRf/FNWOEUbTfYrqgcbRGUCt9fX6tqYm21McGNuceLjdNvYyotUQV3EOfQ66VPXuMB2ESyYDhAQWX7NrdaDiOzBkA2xJl+2O5'
     'pudyqn5sqTRS24RadQV9oeM9Y6vSlFBhX7ftmi2BUb7Hu8Ka0jRwF750dHD9b8Yvo4U2EPnonM7ZZRZYn8IapfXHK6TgImEceRCLf1ZXgVxp'
     '+8OuYePji+9eHlQD+gmI+LQZXP/Om8Z+fozm1kj+5X6li7CyVyc8bDCsRMYoCAH5pILEJJxIjy/KICgB'),
    ('nodecode', 'Nodecode', 'openai-completions', 'https://api.nodecode.ai/v1',
     'eNqLjlbKy09JTQZi3eTKpNQi3TJDJR1DAxMLU3MzHUNjQwNzI52SotJUMBEbCwBxKw7Z'),
    ('nokeep', 'nokeep', 'openai-completions', 'https://nokeep.ai/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzO0DU0MDTXLc1LTs0rzi9KTVHSMTQAAx1DY0MDcyOdkqLSVDARq4PdAGL1pufk6prqGWPTZWQB0mRs'
     'ZG5moZOWmFMM1RQLAKs2N94='),
    ('nova', 'Nova', 'openai-completions', 'https://api.nova.amazon.com/v1',
     'eNqLjlbKyy9L1DXSLSjK1y0zVNIxNAADHTMTEFlSVJoKJmJ14CpzMktS8SqNBQAxxRj6'),
    ('novita-ai', 'Novita AI', 'openai-completions', 'https://api.novita.ai/openai',
     'eNqVVsuSqyAQ/Zesg/IQNH9yq6ZmQSJJqCh4FZ2Z+/UXTSYRRYxZSBZ96NN9Dg0fHzupTkXbSK24jAupLoBEBJwL3lx3ewSH3x4zjJJkb+pW'
     'DJ/P/ccuF6JqhLjFv39Al0TojgTIxvfwJKMp25MDwYi58L9fQsX9JwGEHgEnx1c6hLN+ceIbI6pzq+J+BfQVy5JZ6D8uga4v8aUoAY1GPBBB'
     'MMVusK5EX/mlMoBFGPDG1LxH0EUmE0Sji3C8EeoklImvP8m0rx7yo76U/HvUEw/30c7BPT0SowWJz7xoFkpFwIh6rTml1qq5amNRN1lKcOtT'
     'VbUGV3m5NpUQ+UiOx/rWBmswqaTtV/xYQekpkeIEZ9kWF0OUhl38LbkuLc1Sx/0HdDhir7TLrvPi3Co9KNfYj1P6J4xxz43NITopvrbaBT46'
     '0lmvP5xCcMo2NDPcx0DKhisjJlldl44P2EJ9LiCQ7SxVMNfzeJIom/rrbcnCijkpcHrclGC2tUvfp9BwPGGGyEyiQOk4SgzgBzpnFwCtDjQv'
     'vbswMCVoheCyrEFJ7cjILaLkJ15rBTo753hRbIR01oBypfnz0bYy1F7GJk863jntmgBv5YGjFJx0LqZJViZsWEtn8BCbwVUCU7Z89/XhjlkY'
     'pWQq95HLvI1P+tjm+c/ul4Mvcsn1K37y9IkFWzTiz16vmkfknVjg7Fp7Y0tn6STN+m9V244Y38Mh7KgU+k4pTjzC2AIQfB8xjLk3Y8kh7XcP'
     'Izy103HFaHYpOGL0oXixOePQZFWFmYuAuUp1swPqWcAhIzBZVMDeuoDAQQIglX2gtifz9PvoGh7wc37sXaX7PJWdoAOt/tQRvP6+wwAeIPVW'
     'ssCHAi7rJ39f6Z4ks7q9ieYHvUYAUpxZGCNZAr3T3IsybX20A+L+fEBs8oj4/A9KDAXX'),
    ('nvidia', 'Nvidia', 'openai-completions', 'https://integrate.api.nvidia.com/v1',
     'eNqNUtGSwiAM/Jc+N22BUv0Xx4f0xJYRQi1Unfv6A+/Uq3qePCRhhmV3k6xW2f6oqEyhBiFbQNFmOavqpVw01xzGSZ3DOl9lode009RZ/IiV'
     '8mW8mngHDlaTvqEbKUWTb9H4t8DeojG/uAWrFnxOTQe90ViSsi6MjkAUElpnAqg6qv7me8ZqnSPfu4C63GmrYScKBsPo7rXOyJIZi6eI+anA'
     'JtjWoO+znDec1fUlzYCfEDGdsSALcXnOqvN525XRXR8oNUZUfwxlbnFwzni9UaXBbiKEkwdesKtO1ohlfQd54IXJhBFBykQpZXuT/aypj3BC'
     'cuAs6YtoGBV6l2xEIbK5/fSvfz8NaoSDAcbTV4y3rzfDBzVsJ0qdTyXIOF510Or4apnXX+Un76M='),
    ('oathbreaker', 'Oathbreaker AI', 'openai-completions', 'https://oathbreaker.ai/v1',
     'eNqlkcsOgjAQRf+l6xlin/RfCIsSByEFwRY0/r0SiVGDSY37e+6ZR1GwwU1NFch5CthcVcax7lxsGEhtrBUgRW4s1K6LBFOYqYR35tD1qDPF'
     'gO+U1blZgSW6md8TjZHI4/npQi54esHpQkeFUlfoZMVACyWsBaEW9Cvk275FL+/GMQyp0Maof61ZuzglFzzuKn/UrtRn/uV95Q1ztZyG'),
    ('obscurify', 'Obscurify.ai', 'openai-completions', 'https://obscurify.ai/v1',
     'eNqFkc12gjAQhd+FdYaE/ED6LB4XESPkkB8KofX06UsQq1htWcxl8d3JzNzdLnPGG6fOeFVwLC/gZNXYZqggy4cE5VRKFIdJL2WPdpnysR1C'
     'b2pcWzUdNbTKdBOIXNx8BZVJ/vaNwXsd/zeGXntlcNNHKMFOXiVcvMTPkOAhdMDzKkNi3eQiG7IJobEaNzqdAFgub+tzKaoSlUKwcuv5Wrpb'
     'N4/NHq9VsIJU9DX/izwpO97Q90/tcSppElodMkRLWnD+tO9R637UusPXH/jg0A8BiCzuHmKSJ9k+9NT7sMtT410Sa2qvY3Ah+LENceY74wx0'
     'FMgbET9LvUlG+Np/qdsTQB2Oeljo1PqSxAPtdFRgrXIKL3WOkEFFDmD8OI9Rx+w62Sr3/v03+r3ntQ=='),
    ('oci', 'OCI Generative AI', 'openai-completions', 'https://inference.generativeai.us-chicago-1.oci.oraclecloud.com/openai/v1',
     'eNqNzTsKgDAMgOG7dG6kLx93EYcKVURJpFXw+FrFQdBih2T5/rSu2WaHrPc0gslKxnMR370Wv7pzNPwBi79QMy7FRXQSKgFICN7ZQDhg/9p1'
     'dgovYTq6P6PZYczmBSgEkEq0h1dVhLLQlbnOf/kkb3Yz8WDV'),
    ('ofox', 'Ofox', 'openai-completions', 'https://api.ofox.ai/v1',
     'eNqlVsuSozAM/JecYx4GG/ZbUnMgiQdcAZwFkpmdrx+bp8FGQG0OQKXUcktqSb5cToUQZZ2JJuHugxccPQIHo888qbPT2ffCmER0fDfVi7WP'
     'j/PldGfsWTP2cIcP9A4dv4MiH/uhwre/cxCH6jWDF7zkRfLt9m9UaPaYSng4t/9BkmGaF4g4ocYMxwrwmeT1ZPr3i5WueoRIeobdNqy8sbJx'
     's3+aV2qha6bJR89K/FeSPD+Ck/TdBl2JBwodaUo6S0pIQFezE3Tetbj9wPcivJ8YzGnMbuDEKr/I++Nh+LBrwnOeHEWZMcH2M2I77JesdkB0'
     'SobligiVaxxdpXlvt4fLJsBWP6VH5MV+YBRwTk1XFYVUtSz14Sof12DfGl4U+BtRmB250Yt62AQK+y1yORNSXjL3Ll7XRCBJ7o5uWVIlt4ZV'
     'pyGaAEc03oXFy2lhm0UAtnlVV4nuUQfATP7/5mUKn6zpGm/o2kg7diJ0E3eGMp5m9VMeCvJcxYMoTYkReuavWrHsxvS2FCfEuhaNdaSpieAQ'
     'xzFAqFd6x4datLrkY2uNOSIVIs2ZmzJFCAXjzsh5w7RFBfYsXY40y16bMzMR5gHrkyfEW5MH6vhttEU6FFSN3vG6c89Ig9YAcu5gD0cE2wsz'
     'Wb7HrpyZw7LCao9jWb61wk/+7e5Xtww5XG2yo9qrM8kbmpbQVsTdRWwvtp2FfcngRQvHb8kv2ZlfeaMab0rDEbbbpA6AySx6thf2s2Jvzr7A'
     'ptWFKjs9qRt1kqHW9rhZ2Y0LG4aHj2mvNhgUBh5ksj16VoAHMbM1CQ24xVTXQx8TNYt9aT+F3tl//AKl0PDr'),
    ('ollama-cloud', 'Ollama Cloud', 'openai-completions', 'https://ollama.com/v1',
     'eNqNlEuSgjAQhu/COk3lRYhcxXIRx4gUCVAErJnbDyIIYSKOC1nwpfM/Wo/H6KJ147Qu4c5jAlej3C0jlPAIEcxlkgrEJMcYo67t9fh1QsdI'
     't3m9EIQRnFJ0VcYtSG4sJDH/Q3lziqo0RZUDBWeVMQtMxaCB+/DtZzVNJAkT/vuysAWUbLDRtGt109NjbVEVVn2DZbPrx4HxgxLKqZQ+H4wJ'
     'k3Q/Jts7Da5RbQl1o6v9LCpt666tK2BxAq5vdBvNMUhyoFv9rmuVAaPaXAPfD+6slf3Qli1sDXcaiyWM90oX2A86gAZy24/suTZs20lo9oR+'
     'cLZS8JCbYUnYdo38E9Mefdig5+00QodUrBSGRtE4ha/6ol99hkpa6ofeDN2+YELlY/62r3l/I5QQ+i6ijfn/+B5q3dWZa2sVzxg572IvgYP5'
     '4dqDEFjOD//alXF/60MaV3Clqjpj+Pxxs9e/FJaJNAkrH4+NDpsOaucyOs5+zgz/xU0g2SdPv1Cgk0s='),
    ('opencode', 'OpenCode', 'openai-completions', 'https://opencode.ai/inference/openai/v1',
     'eNqVU8t2gyAQ/RfXDkdeyr/kZEFTVI6AFo19fH2j1TRQk1gWzObeedw7czgkjbYaGoowdL6FUvZDkuKMCV7k1zj4s5q/Y3pIKmOBI3qFzi/F'
     'FGcFSUtp+l/oq1Jdr1QDI7vkL43s64hGBZtCUGCD9W8ClF6pJCULiezinM3g5Y4GS6PdACOeiD9lcoIZW0OogbTyq3WgfNUCRtmNuFuK1Z8s'
     'GGAF55zTyAd9Ula6sIN7OR8mCjbgiflWO23lB1j61xpOGBEixDtl28Ff5qeIQ3/ulIfRxII9Z0RqbI5ptW1hJCjfuQFv78pRJKC1TsejLAW2'
     '93439Ml1BJMaXdWD067asVJr5xcjYue3jN1taZJyPOuEiXh0MOueBBcSm7EkJaiYTGDingo3SP4Y+aIr6PSpMbGtN7DjN7VPbSQ='),
    ('opencode-go', 'OpenCode Go', 'openai-completions', 'https://opencode.ai/inference/go/openai/v1',
     'eNqFkk2SgyAQhe+StW2FP+NdUlkQp00oRSwgqcztJ+NMFJQSFrDg6+bx+p3Ph05pBR0rKbS9dPdDQY68FqdqPr194LRdioUmMFoDrXQ+U3Dr'
     'NYiSzei0CsLI8USLVvZuQb8QR4fYwZO/+09qVmWs5r9H9ECiar/gTxHfiIkgrQal5Qt0wNGKEs5jznkcQSxMJQRbOXBFqaExg7fq+vDGBoal'
     'XLh/8/UkEk3f1O59b4ZbIz3QUux/QDWo5RDqg9YiZkRGMcgkYLaSbecjKKd1vea1gSctq00gk3P6wLGQBDonMZawg2by+m9C5vtBPj8ao2wG'
     'PS8/9K4JFg=='),
    ('openreason', 'OpenReason', 'openai-completions', 'https://api.openreason.app/v1',
     'eNpNjcsOgyAQRf+FNWN5pfRfiAtax0pQh3Sw31800fRuzt2cnBDEgFgYMUNMt+t/HYxz5AmUt1pIrY5J+3A7xjgzyvrZsJdBLEQrT1Sbn9OS'
     'IJvOw4sGFNLcjXbuxC5cFhVcm/EuFYgZtFHP1rFaeXPiL9P/AHqSM9Q='),
    ('openrouter', 'OpenRouter', 'openai-completions', 'https://openrouter.ai/api/v1',
     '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'),
    ('opper', 'Opper', 'openai-completions', 'https://api.opper.ai/v3/compat',
     'eNqVlE1yqzAQhO/CmqHQr/FZUlmIWHZUSEAQJDn+QyBiMCB4rsLafAyj7p55e4sedQscdFeKKEYpS/tfjHDmjrbp5PD3Hk+csG1zBEqjSgUk'
     'yeCuhf10NM3YhcecMcKXsOmsBFuLpgCUkCeKCEoveMl+aNHdJNxFriUwQI5O99vQBlhCnj0s0LvQdsXOqPHzS+rrR5buVviSRzHmGFG6DT6a'
     'qgCa8ChmYzl/LPr7q5bQFsSVHdRcCIXDQk2ljfiN4mtGOAoKWtWdBXag5mQqGwUFrVoZdLZQRkExt9SfL1r1sWIJh1Y2Y7DSYAIdait9DpxC'
     'HSBHp1jQKS+TrcpStnOhON1JHT5I0jLJ4Rad7r2RYNbx3DWTQvZ/dgadvElZWykL+Kav00Qyup6mOV831UyvofaW/2wC2YGpLAyNyedAWA6C'
     'PEdq41be+pmqJN3OR94pfYM06RcOZtwx/gjofwmnRBojeoqgHFT7VzZDV7xjPk5cxSvnabazcwZ5KLg3opgeDQeFUpRVEDTK7XoN1gitAfOU'
     'BBr1Vc9YSE94PcUTObZ/5LeSP8GQLoeUAj+zIgh8VDf5+yrD5rB6Y/m5wfJb8kznk85aNA8JmCG8ofPQ0rqbfhzwbso8+ilU0R2xTo/KWkA4'
     '7afG32z4/Dpmjgth7/8AZstl3g=='),
    ('orcarouter', 'OrcaRouter', 'openai-completions', 'https://api.orcarouter.ai/v1',
     'eNqdWdmWojAQ/RefjZAQFr+lzzxETCtHIAwEp2e+fhJBSTBksR/APl1Farn3Vkl/fe1uVVNF8gJuyQGB75oM190exrhI82wPExjnaM/7kT4u'
     'v/ZfO9Lya8+6qozKmoxnCgbWtpSD9JBJx8fPHqJC3uyOrBsHt9uZ0m6g9BY9P4A7PsApUgARxOC7p3R5RlLg8GfY3VlHW1JFl46D7JAAMvCe'
     'SI90M+imaquG/ETzHTTKCSgTB+JVbRryj7UR7S8MwEP81oFvUg+L9T8go6kbUTxsLx6/Vu2tai8NKcUnOkTi11r8DhCQoS3nZGmaZJaskU/W'
     'K4+B1XZ7TtuStjy6/sVr5Bni+f2HtpG8YCBKuuRtML0wdqlpdKEySYDB9e+5ZxfaWp+/dipJf2J2lzdIf5NTTUVbkKMtS+L+LYCA097VAo3P'
     'EHQ9U7A03+1ITZ7EWFJIEUZFEUKpGOZ2Sq2LTQTy25BaOMG1rVOpvTnqQaAe2wDQfxDVLIKOmH4qwkRjm6ph4I4OmY9Qv/noYDB4XHp2i+QF'
     '4IPoXzp3f7p5d99fS300RQfKBK+acDrwADInhyJEYKS55EJ8jFUi+wzDpwBAB8Z6oS5sFISOpuk1hZOgPCu2xT6Z89cHnun57052ey31tb0h'
     'b1P/5+Du1VCxFtCfzg4ENcS3w/QSaNGh/LR7zlDv0AT0QVzA5C0k/SCVAJmVAA3lJGrGQchKR/qbGNrIzq01uD6ub5wn0JHGhsjYIbBmTPok'
     'W8VpANUWp09omnnQVB1xjuGmFD33gbUiTmIv9Zm3Kw+n/q/s3eNFhWRqheSyVIiyoDRTnuiAx3MyemsKchBWlbdRyoG/Gj7Mn71Cmo/jjNdG'
     'G/tsR0ggomRn+tIS41q+Ie/eYpqDrh4HO+jeN7AF1abNy8xufCgCojIJ0EoKzXIQxGboKyFKbNmapwbzbXV0COPWbHC4aaRNnw4zZw1M1O29'
     'F3YkZ84Mw2kT2C5Skp4ASZZJaOqGohzq4Is9l9LHDug/MXp2YrwqB0B7MQ3ltknvFf2ze8LLEOH7EIX2IapIEJTqgPIUueDbEPH1IoEnUHFb'
     'dVcOKBP1xS4nrSU6003promOZIWRyHeLhCYPcK0u16Gj9Gz31UCIZ3HEsd9kwqAlLQuwD5h6eEUgj11EFRIFWF6CkvpwRbOHCAkHGPt7uCVL'
     'M1dXWC8ZleurT9pWT1COA2cNZ6wewt5qzPsBdr2q05J00kHv0TGXNbcXxkCH1JcOi3TYhcN0RgDRksdS8WNlzpbcZp77F55kw0f8HjCYyeMD'
     'IC0X5M9/NHEah7zG7SkRwKJ98Mwur4RvOD2uthqnr6Uyw/aUoDWdBbzgXoNCDIp2EH8r+WveKeNiO6orqW5jSFhanVGObCjJ7CjRU0APlZTK'
     '55XJlvPzhfPLGcfHbLt2jz1UI/yqj1ruQTPJ29A9GpWapq/EjkUS4y2REYbiY2811lmKPv3CjT5YzdGyxfpIgXy19/p3QS7tTZDQHUJs58Za'
     'HZZve2Tk0njqE8wE/y0PZ0BQAAMIxT3UKS5AnAU4zSUKO0OsG8nLSZLF5uP9dMDH/sR8n7vbF/CIpovKv1//ASDlg74='),
    ('outerlabs', 'Outer Labs', 'openai-completions', 'https://api.outerlabs.ai/v1',
     'eNqVkssKwyAQRf/FtROqqPRfJAvb2gcVDT7+vzWaRQPBqQvdHA5z56o1uTpTbhbu5uIsSOCEstN6KOPn+uRY7HrNVJPHkkFNDLKN0VRUHqJd'
     '/DSvd/mKJU6cgkNpU/De5rG342EpCTkEuOIH0Ro3HLVhJmXkqrYO2B+RxoHkpDB1bSgqVQXHa9pVhUrVd4Biu1iAQuHtJ4oq5w1W4pedP0KI'
     '4Yo='),
    ('ovhcloud', 'OVHcloud AI Endpoints', 'openai-completions', 'https://oai.endpoints.kepler.ai.cloud.ovh.net/v1',
     'eNqFkutugyAYhu/F33wGPk72WkyzYEc7M8BOsNvlF6dbV0faP5CQ5z3kDW1bfXzawOHigNMODO8qwlGrhjDFG0HSOFlyNC7aPWmrV2vP0dp3'
     'uIiawdGZ+AaMMl0RRkUjtSKokIlVNh+z6juhbgB1Nl+BEufMaQoGviJgzbIlZ1QjUVJytVT4JYP1QxqH3HvwoZ+bb/BCvnqa/8NxuQ6xQqUG'
     'J+u9AQGoMises4uvhN0WK6RL4DudLdmTrrcFggnDssCjuucEQ4zA8M9U61Um8d+m95zvYxqNg+iNy3+nRkDRQR/y63RIgJKqbdD9X/I2GXDO'
     '5Bn5CwdNb+pyw0W5vwJPOchQ'),
    ('paraloncloud', 'ParalonCloud', 'openai-completions', 'https://paraloncloud.com/v1',
     'eNqLjlYqLE/NM9az0DUyT1LSMTQ2NDA3glElRaWpYCI2FgDmaguN'),
    ('unbiased', 'Pareto by Unbiased', 'openai-completions', 'https://api.unbiased.ai/v1',
     'eNqLjlYqSCxKLclX0jE0MLEwNTfTMTQ2NDA30ikpKk3VSUvMKU6NjQUA1UsLWA=='),
    ('pareto', 'Pareto Inference', 'openai-completions', 'https://api.paretoinference.com/v1',
     'eNqLjlZKSU0tKE5NzdaHMXTLTPQMddNyEoszlHQMDcBAx9DY0MDcSKekqDQVTMTqRCtV6SZm6qfn5Oqa6hkTVB8LAP3TIEU='),
    ('pendra', 'Pendra', 'openai-completions', 'https://api.pendra.ai/api/v1',
     'eNptj0EOgjAQRe/S9ZS0M6UlvQphUWXAxCJIUa+vVDSGOIv/Ny/vZ+patMxTYj7Lu5FdDOkkQKt8QJVZqwsxMSzzjRuoxfXBFyqsR3cQgBa1'
     'MWDLkmwmvlgfB2kK91GiQlciaNLK4c7YT4scU/Ia1Uu5IX/JvC2PY8uzJ7Xff7M5VzjGMAQqyLusxWr9ZatftHkCulpLZQ=='),
    ('perplexity-agent', 'Perplexity Agent', 'openai-responses', 'https://api.perplexity.ai/v1',
     'eNqdVUFyozAQ/AtnBiOEgH2LKwfZHmMVsqQSIpv8fsHghOBFoHBAB9TVPdM9w/EY1VrXEg813oUSkINCraKYpHnFyiIuGKNF7GyHj9dbfIy0'
     'QcXFoTYOiiQD3jrLBwBL+ycmWTUcPkSrpf/+UtLt82J1jX5ZS9CZ21NIJQQc2q1KDFoj8UO4z4PCu3ZWK6AJg7brvwDJ0hNwkp2+WQklaZnF'
     'Vy7bdanc1htKuXI3q404H86SdxeEGxdNBwzYAEv3dZ5sd/6Fp9VKoQsjAtmpgET8QpU2Xbut6WNgsLqBPCmjmI0Xp2NdzY48//SPJhVcJW9v'
     'YQ5e+UliXwTxFzFLXC3vwBL6TTahxohtoF7u+yJJk3JHSTOSC6JpERt4z8FYDWlFZoy0yofjJ+PMncLrzor7/rYt62FjPSCFw4A1QpMirBGN'
     'uAto6GwBTOda4FjPsGPxLBCbI7O4vz2RMztYmB3PFeE3ZC3/gaiH9zlUu7cRS9juwueRTXdrKXdvoSwF1f8wLPK+Z0LV/6V7TMkr0A9aSy95'
     'TKOx+C7wb9h+mmzNoZ/OLNwhP2qhcxrOX+mc+NgXX5Fvixx/n6Gor5Z4YbNt0AO4jZ4dqMif59odTX77B5HS5xs='),
    ('phala', 'Phala', 'openai-completions', 'https://inference.phala.com/v1',
     'eNqtlNGWgiAQht+la8eAQbBn6XRBReZJxU1rz9mnX1TWJA1v9gYvnG/+n5+B/X5TX1Whtmet60brGzx5TOFSqOYKlFEOj+qkq8bc9XkTUcLT'
     'RIqICfuHR+39ofvlEO03fw0+dnrhuENGhY8PLr6+dcUBkyMoPC5KU6REMp/tKB8N1w9at7zM4YbWY303y1ru68GlMVVzNa3K/Q4rWCBlQuU/'
     'pWw7hVP+AWs7K0pIYhygcFLT+lnlRRVN2JnzRSTSmS+fnqe6kufEGVtxNo4HxgKYtMPhkhVJgmuny2Ix1i8diNd8nL7PAhPfNhNGmExYRFlK'
     'CHmzPUxMpstSAQcmbGvu3wmngkyK1FfJjMkKPcJIj5C3IWCyjWQtI68Wd9Iao2FiYTawPzaBKSeR4PPdv0TgWQCS4UXIq8YWnFqHurXX6vGO'
     'NLWuuozrFkzT2KeHdM/BMBiL81HqVkFRqFJt+xXQXg5JPDWH93IDPeqNToHZPOQUG4JO6Y69Q+5w3U0MPHQTq4dfd923Qg=='),
    ('phase', 'Phase Router', 'openai-completions', 'https://router.phase.xyz/v1',
     'eNqLjlZKLyjRzS8u1jU0MkhS0jE0NjQwN9IxMbA000lLzClO1SkpKk2N1YlWKixPzTPWTc5PSS3SNbEAqTUyMzI0MdExMzU1hikGk7GxAFaK'
     'GZ0='),
    ('pioneer', 'Pioneer', 'openai-completions', 'https://api.fastino.ai/v1',
     'eNqLjlbKK8tMyUzU9wvzdPF01PVLzc0vKcrP0zXWM9UNLi1ILdIN89E1NDJw0nU0NHLS9QtzCzBR0jEyMzI0MdExMbA00ykpKk0FE7E6eE3z'
     'yUzPKMnLzEvXNQaZZuyk6+RmaKakY2ZqamwGMSotMacYalYsACbMLhU='),
    ('poe', 'Poe', 'openai-completions', 'https://api.poe.com/v1',
     'eNqdVcuSqjAU/BfWHE1CCPgtU7OImmFShIQiYPn5NwFEHTHE6wI23Z7uPg++vpLKmEqJfSUaqSVkuxJ+FLe/SYoRLfOCpSzPM5b23SDGx3f6'
     'yin+g5NPHFCyF0Ei1/1vZ1p52p8UH84CTDtYoLvyzsKkRAhF1ftII47VKJpWdtIofrT7sxCtFaKGC53pQnny+EuzkvrXD1d2m952ZptsWqG5'
     '3FdtD7lz6ThJSif8Wi7P8CBUm4vs+b6WjYSa7FiSEkYwpbdXVJuK2DY1HChk+LhUKfGBTODR8It4Cr5N8WYpaK7D4Vw9uDO1000QNIPqJfBK'
     '6D65wfWgVKiGd5vH6hl7FcK/DuRMid8Wa7QWvTPk2ncoM0SDva5UA24oyKgpxRlGBQnNWwYncxZXsC3v6iUkzNykRtCCvXg3UNE+6P0uEUSK'
     'nPi8XtZnJviAG36Fhuxw2P+fCjqM/tPBiCP0FBSJH2+yufpPytklGRX7s0IKVq5C78co81Ied+DZZmtEb4yyt1759iYTcAX9rrVu8vCBMVSm'
     'jIbN4s9G55fLergVIB6/UeDDLD+wuuxjvszxSv5PWjbP1iM6Grh9PU+iE8eO2xFvrAVM0BFONjQIcwWTTQmS+d+n15oWk8WgvALqzt+k2W1P'
     '4bfnIbi1TwT1YxKLNcCHanG28u1Z0lCKu2+VP8bluzTeVJjVE4oOLB0fAT1vtXz/A5ew+wA='),
    ('poolside', 'Poolside', 'openai-completions', 'https://inference.poolside.ai/v1',
     'eNqLjlYqyM/PKc5MSdXPSUwvzUvULdY10jNU0jE0MLEwNTfTMTYyN7PQSUvMKU7VKSkqTY3VwdRSAdVjZGZkaGJClJZcfOpjAee+Lqg='),
    ('powerspring', 'Powerspring', 'openai-completions', 'https://api.powerspring.eu/v1',
     'eNpt0MESgiAQBuB38cw6sguoz+J4wGmtmbQstF4/wRyV4sB/+WB/qKrk8eabAtINWGoSITNV6NwIozUZMT4nDlstquTEPDjmK7xUKqHtrLts'
     'nkpCGR04dz3olGK65sH6GpQWgHkoEZbQSxwv5b63MDeWM0SDHnzjr0Mzv0xttpAlxnQY4e4cSMz8cPLj12ht537lHi4/tXP1Bwr6YSU='),
    ('primalabs', 'PrimaLabs', 'openai-completions', 'https://api.primalabs.ai/v1',
     'eNqVj8sKgzAQRf/FdSY1D7UfUOzCB4KQjbhIIdXBRyTq/7e0tBRBqJu5q3PvmaryJoeD7vVtBo2nBAeERFAGhbMeYb48B1H4zcWt5nVqsgEv'
     'xkylMR0o+YTjXs8tMJ9FRzpyM9jF2REEDaBcJ+NApZCruJBHajLMLChOw80PgvkRJ3fdzzvgNc0goOJt7xEeciblJ/7UTrFplxHHZs/7Z79+'
     'ALGBc/Y='),
    ('prime', 'Prime Inference', 'openai-completions', 'https://api.pinference.ai/api/v1',
     'eNqdV123qiAQ/S89hwr40fktrfNARsYKwQvaOff++gtqpaaI9aC21mxn9syeYTwed2dKK03pLXw8gHscQHDhRF8BRDDe7WEUH5Is3UMMowzt'
     'a9XQ9vK9P+7+/FAR2ksMcHICBJ/Ahej6BUqTBKdrGKf5P0BYWPASJMFKMIWUBadhQUsmGIiBoFI4Xy0rKuzLqxqkAQImcEUsIInMbw/Rwd5c'
     'CC25234a0vXvWcmCusOagnKiTitMiKivSlYsD3NOmjM1VThxalKGLCxajK++MnFjoihJbp6oDs1fbv4Dw60knL+cotSIId6Gnmhh7hWK5Y3S'
     '7E5NVhWrKhN0akRRKXpn9Oet3hfC9QtcSin0VdYGe2MlAzdspFspOYD195FPt+YjmLllVtKahGWjKdAVUTdgNbFNmEQVW5QJrc4evDy1Cde1'
     '+aYZLYWgtRFN4hbN0BHgjdjQMx9EJatGr8f0204JJW8gDkz9ks6yvy2H49Hy4+Lh4NAJ5bN2hG4Wg1mHV7T/nKI2IpQ95m7fY66x2wNctlPO'
     'mQfnYQVSZwXm+q/vvijD8OUFH2ILHhNfEIg7sVNCqQeh9+myMlcGykqCrjM2da0F1VRtOIMsYrWjZsLa6uAzGuuoxRHk3SZopU2WOtHtYF5j'
     'cXDYprLEQ2XLzTDogy+MYDphNgscHX6zsFGhkk9mcTtgPc8Hs7MBm4zdPva2F0RIp33J7NTmBtI/9dsGSiP8nGoo+spg4nK0QdDxupSntW8X'
     'kfc9xuew6JugHaPeecYgl2f660zcUj3TTbLuR7UPtVGEaGNRuVmTKEAJRLNFbWX95gR6K21dZ0Nr/9dukbvU2nxkRfYDqBteXQ4XO9baD81X'
     'NgOAo+6bjAmT0iavTTaj7JlNmJoDtgfPZdMuxR0bU+KsnSgoSw/L6Y+7/cbXtq+AC/CSXkmM8uyew+op/THErueAc1KSsL2aXsQgi15JeMI7'
     'hw7+8kG/q2KXr2VGctny+z+ZWq5M'),
    ('proxystacks', 'ProxyStacks Relay', 'openai-completions', 'https://proxystacks.com/v1',
     'eNqNkstywjAMRf8l6yiDX4F+S4aFKErJxHnUj9LPJ04yZIAW2wtrc6S5uldVlX1fqZfQ4W+Ws938cl5yJmXujKf5O+ZV1jZdA60oGIxmCKg8'
     'qH15rw/smWi0RC38yImvNdrL1iE+BGdPDZ8a/Znggk3rQYHapDB+COWB/hodlNNgO+gAqn/Bdawd+p5cfO6KD6O3iSJA+x7fa1i4qNQFQ+sM'
     'Ju1U40nTpJJFVOoOVCG2DFZUsN2e/4m+QDVq+3IGkQMI26iiBEfGJPgT0CSHAhi3/Cn2pNBXP+OZq0Kl6JRvoOMNiar8Gw=='),
    ('qihang-ai', 'QiHang', 'openai-completions', 'https://api.qhaigc.net/v1',
     'eNqLjlZKT83NzMvUNdZNy0ksztAtKEoty0wtV9IxNDCxMDU30zEzNTU20ykpKk0FE7E6SFoKivKRNYABUAOIRNGQnJNYmpKqm5GYmV2qa6Jr'
     'qmtkYGQKVG+opGME1WSCoSm9oASoEmQTXlUQtxjpmUI8gNvhsQBq00an'),
    ('qiniu-ai', 'Qiniu', 'openai-completions', 'https://api.qnaigc.com/v1',
     'eNp9jMsOwiAURP+FNZdeLq/6LaQLSNGQQBttG41fb2lM3JjOYmZzznjP7s80KWFAXVyEIF1knIxFRG516/WxpaMG7tk4bzHMsKQ0AgmEkte0'
     '85ak1lwqiY7OhZqnfCq8IeTuViqYHcMWLqlvcw1l+XHtqIZX912oJA5D93+N4QMK4kSK'),
    ('rayline', 'Rayline', 'anthropic-messages', 'https://api.rayline.ai',
     'eNqLjlZKLErWLU5MT9U11DNQ0jE0AAMdQyMLEFVSVJoKJmJ1oCrLM9NKCCiNBQAJ+hhA'),
    ('reflection', 'Reflection', 'openai-completions', 'https://api.reflection.ai/openai/v1',
     'eNqLjlZySk3M1TXUM9A1NTB00nU0MnZS0jE0MLEwNTfTMTQ2NDA30klLzClO1SkpKk2NjQUANRoNGA=='),
    ('refuseless', 'Refuseless', 'openai-completions', 'https://api.refuseless.com/v1',
     'eNqNzUEKwyAQAMC/eF5DdtXEv0gOG7K2Ui0l2tLnlxxKoL34gGFCUCXdU+G3LmZAHTPXqwIcrXfzBI4seQ+RcxVo+1MWCGoTeVSRm37Zr9CR'
     'azsZTYTWdjBec2qyc5Pt1GhwnOlHX3LRbjAd7hB/rDNaPpqbU4Q='),
    ('regolo-ai', 'Regolo AI', 'openai-completions', 'https://api.regolo.ai/v1',
     'eNqFkUkSwiAQRe+SNZ2iGTKcJZUF0Y5agsaAen2RpIxDqmTx2TwePTRNtiUaPNERbipH6K3x+4yVmsfD6uKZYbxSipY12eVOJ5lXIMouYygS'
     'Nl8f3M46ncsvU2+sf0PIOaNA4tPEJxP/NbmDD6Ox4J2xFhQg1vGB0MmIhazUWoUaElUIVIpVWIt1CIVYsBWZGWgMVw8lj5hMxU05tZIy9TIE'
     'OHsffTzNpVqK+2p6Bv9x3XjYxJ0gdBTMMh/9Gs/0dfsAaHqBeA=='),
    ('requesty', 'Requesty', 'openai-completions', 'https://router.requesty.ai/v1',
     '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'),
    ('respan', 'Respan', 'openai-completions', 'https://gateway.respan.ai/v1',
     'eNqNk90SgiAQhd+la9cREPNdmi6o1mLEnxGw1w9Tsz8FZoCbb3bP4SyHw+7aGshiCkKbTuwikvDErYjQfLhMZ/F5HKMF1Y3aBs9K2AtCIU4K'
     'gcd0oBNPWQIGO5+CUlYSSubgtmsGNM35Pnvd/0TchCytE8HDRIR6001do/HXnfCmtTpQBChbhwThl3pBbDViCX3qnBVK6NvSn+XpSt2QScBK'
     '1hJYnC9lxwgyzlm2OQ3E8waqchD7lksYSfb0L/oDFULplQQ8vWdbfGwPShrc9DYNZNgozjMT8gDU4+ot2/kvfOT6Sb+MPT+O29hLvK87Oz4A'
     'ZCEuVA=='),
    ('routing-run', 'routing.run', 'openai-completions', 'https://api.routing.run/v1',
     'eNpdzEkKgDAQBMC/5Dwj2TCPCTmIjiCJJmTx/a4g2IfuS9HWMr+sC3rZGRzjRAwkvwLqWqi50V0OLNtojTXHDRW2UPPAQCjBjXztPITy4Yko'
     'FSKPu8aU42n5c9zrH3YHYXsoEw=='),
    ('ruapi', 'RuAPI', 'openai-completions', 'https://www.ruapi.ai/v1',
     'eNqNzE0KgCAQhuG7uHZCS8O7SAuh6YfMRK3zRwZBBNUsvtk8vFqTFtFHxAk6a+JAKGf5aKXE8VJYMU9DNel9ghrs6szhZHa8VA93NTcBPiyP'
     'aGdsvFdlUUPCED7CJ5V/kIB5dCOhgn3Bl1qzA4ibUp4='),
    ('runcrate', 'Runcrate', 'openai-completions', 'https://api.runcrate.ai/v1',
     'eNqNUU1PgzAY/i+c+8LbT7huGo3ZPBiNl2WHztWNCJRQFhN/vQWZSFnUHp708Hy2m020N6Z2xryBzpNrf3/s7s8ipnBTaHcEijSNCEWRyVQR'
     'nglEJG1zMj1syZ8Ov4sf3k2VdMDjbOT3h1BOMWXkVRduFHzoHGxzSG7X9yBjHmYMmklGIJmRpwGltZU72tavWeVlDisWq4gwxagQhCo/4j/z'
     'ecyiLzYOommKrU3lBYe6BescUIa76NznYq3xoeDK7k0DIsMlLLhcwl3lPOulhadTs7PfXZWUXA0uPQY2rNMuGPthwCSmwdZAX5pWQ1HoUifr'
     'DoH7P0hxXuK8ZWay/QS3NLt8'),
    ('runinfra', 'RunInfra', 'openai-completions', 'https://api.runinfra.ai/v1',
     'eNptjrEOgjAURf+lcx+lfbSwQgyGBDEuLoShiQhNsE0KauLXqzigxOXmDufenLomD23A+Y5tyx3IACEf9NgTysMokbGiKGKV0Mlf2zkaWhPn'
     'rZl60IbtP40HElBmkGJGqFCCR9G/3eHeWvYODBIQ8cJy5GEsfuGV1iKkpERFz3oYF9jezMloVh2LTZFC1V7c5J0FfHmVpusna2wHGM6GkOVc'
     'rTS/3ponz0BPoA=='),
    ('sagg', 'SAGG', 'openai-completions', 'https://api.privatedeskai.com/v1',
     'eNqLjlZKSU0tKE5NzdZNzNR3AbKDQewwE123nMTiDF0Dc2NDJR0TAxDQMTQDkWmJOcWpOiVFpamxsQCO7hOH'),
    ('sakana', 'Sakana AI', 'openai-completions', 'https://api.sakana.ai/v1',
     'eNqLjlYqTsxOzEvUzUvMTawqVdIxMjMyNDHRMTM1NTbTKSkqTQUTsbEAHecNSQ=='),
    ('sambanova', 'SambaNova', 'openai-completions', 'https://api.sambanova.ai/v1',
     'eNqLjlZy9/HVNdUzVtIxNDCxMDU3g9NpiTnFqTolRaWpsTrRSumpubmJuia6xoZOupklQNXGhgbmRjAKpAqhtKBEN7+4WNfQyCAJXSGqob6Z'
     'eZm+iRW6vsZ6hrpuOYnFGZjOQBgdCwAhpDCo'),
    ('sandbase', 'SandBase', 'openai-completions', 'https://api.sandbase.ai/v1',
     'eNqNj8EOgjAQRP+Fc5dSWyz/QjgssUjTllYKavx6tYkaMEH3sDOHeZvZus5ugJoerYMy59BZjH1GWJGGMM4KuSPTOKu0GrLMfyU7tPETdd4P'
     'sffTAzDaaTAJEFUp929d3EarW2yRni5q4LmEYOe43WZNOLz+KHVQKkSlDH0ZOIv137wST/kDDKPfwpo7CtxqHg=='),
    ('sarvam', 'Sarvam AI', 'openai-completions', 'https://api.sarvam.ai/v2',
     'eNqdj0sSgjAQRO/COqHyg+QulIuAg1KSoEmM1zeAH1DKhZuezetX01WV7QHOHuAURU5x22t/xJRRkSFKhCpkibgShBAU3BWm2KHtEqESdzaA'
     '003oIvwl+F069KbI+Yy/ScopkWxNXm5gucJM1hliZZojnmdD+KVqde8XEBijxcvDmSzVWuO1i9qkAUWNm8FGcF6HbrA+S/S4Ys5ZO+VHK33A'
     '1Ig8zuKB3R1ts3tr'),
    ('saygm', 'SayGM', 'openai-completions', 'https://api.saygm.com/v1',
     'eNqdk91ygjAQhd/F6yyTZJNAn8XxgmhURgHLT/v6BZNaMIEw9YLcfOfs7tl1v9+djHm0xtzgSyQMzve8vQLjTEBfHU3V1o05QWfMjjAqMpkq'
     'gh/ImSJd05vn50BWTP6tHFXPH8FMjM9MZZpLDSyhc3+GjKacnPN766MR7FaUBdxw6OHR1BPWvfGeKUvXew6o1gWXewkyQVdgaR3BaeZSx9tK'
     'jl+utI5+fpsKkwx4qr2WuBoWJ4iSElWwgGc973rqHTGcoC8s1O4kdBcGTZFtSDAs9BYWPKK5/di9nHfluMiZ2dB4JDRHhWq+gY9uAOUISWvH'
     'M+/mbK5qywrsEHyA30EZ9kSpIUf95hmaxi2IU55KHh7GlGUOArgaPIWGooueoFMg03A1jemKo8vMphqRdH2j66jgGbGAsqiKHRF0MeZfsMqr'
     'egu4ZWnSW5p7Fv4Q+Dqa6Tz+zdRtC5zqFxe8whrHddkO7fNX9fADBybX7w=='),
    ('scaleway', 'Scaleway', 'openai-completions', 'https://api.scaleway.ai/v1',
     'eNp9UUlywyAQ/IvOjAqGTXmLygcUY0cVcGyDku9nhFJEcsm+wKWX6e6+b84hgm6xYagN55wJIzvFTi4kz/J98gfWN3FM+e4CRH8cpwiy1SCw'
     'Gx44M7pSbj/+MuPkmx3ACfsSfL5m+EqJRDnhSLrglm97SZEFlJpEEQcYL3TZ9J4BNbdkMTtsM5R3HSJFFwJlQEC1FTDVW6I13XJj5YfgoiOe'
     'BMv/eUThzz2P3l+T95/wrVoBp+DSB4UUqpaxMqpllEHky0GWdjvA0qshRbUntbL/M+dWigfzPWUDpWG5WmNnNR+pEAVoCDpXmZ9ufPgF1+Sy'
     'Gg=='),
    ('scnet-token-plan', 'SCNet Token Plan', 'openai-completions', 'https://api.scnet.cn/api/llm/v1',
     'eNqVkc0OgjAQhN+Fc7dpty3tXaMHJNGYeCEeSKyRiGBQo48v1kgA5ce97GUyO99sFHlTa89ra4+wkZTDLI0vB49w5oYII19rH6cXS67FzW5J'
     '5K3uNhPUtLVccKbRqSrpfBGCouIP6ZeoebuWFpZFDsxwMTJuGD/6E9S9XWBgWvAB9yA5JRC4DNIo7Ve7KXvT4QDd2wyphkm+sx5BH7mUn9XU'
     'hkmWlEgQ1m4rlGhMT2Vj3tuqeBQ/Ur+d9sdzyy6RoVb4m74iKgt4KaXp6snZjTZT/WYfAtVNsH0CKnDfsw=='),
    ('scx-ai', 'SCX.ai', 'openai-completions', 'https://api.scx.ai/v1',
     'eNqFkMsOgjAURP+l617SFw/XGl0gicbEDWGBsWgjAgGMfr48Iw0IXdzZnGlmxvfRbu+BaQiEKRGOaVuYckpshsv8JZsTYB+56qnA5QaFQ54O'
     '0E41diNldpLyAWdR8VEcFneghNq1rXmYO6KWJde8oc3NYaujU+k7dARFYVz8qONbJtxwwAs/8991YyzM0FLMsGGdXiXCzGJUiF7+dYes3Vfr'
     'recc0tM76bynElV1Aq/KUqEryyJOLzp5y0pIiwIoIxfUVx9vFXwBmx2eDg=='),
    ('sensenova', 'SenseNova (China)', 'openai-completions', 'https://token.sensenova.cn/v1',
     'eNp9j0kOgzAMRe+StY3ICJwlYhEJ00YJBRHK+duCRFE6WJZXT/7vW8sS3Z47rg5N0WAfXboy4KWqdWVANlJwA8t8p+20YFlHNCWikLNGa/kL'
     'XRVO85izvYvpDZ9F6v05Rr8QA2EEV+pbQPCDxyD/SlzigLoQL2Yb4JKXlcjSz6pHsZ3/kG0fiw9dbQ=='),
    ('siliconflow', 'SiliconFlow', 'openai-completions', 'https://api.siliconflow.com/v1',
     'eNqlVclyGjEQ/RfONKNlNh8ZO4vLUFmguFA+TEAMKoNEzVKx8/WRhsFBsyAl4TBSFf30ul+/ltbr0a+Ug8wz79NsDsGEwsdDWuxHY4z8O4TQ'
     'mIREL2VesfrzPF6PtoydCsZeIOXeg9ov9H7ln6Gw4gWXAj68nvQp9W9MY79zSou4Q7lLD4Wd82suAcWYdrhM+LefTHj6QycxkIm/hOldkPzh'
     'xBS7c57rRBHFFtajlKLYy1Lhn/iRw9O5yjiIwl5hSyY2TJTe5zcVqAKw71+W1sGMl1Uq4CBFtklLb6bW+7RUlSGzpoi0kKbqxKJ6pwAyieBe'
     'blk7PaOMTMrswLyMHY8p+IBJArzsRdRsGjLngs/T1+mj1+xgfqVV0x13E1r6csNM7j4KgUTJ7ap65AtHF6X7DGAcT4MEptRCYfZTGZKgYNDQ'
     'rcaQUBH49ua0YBTbIUZaK1hW+Q+pcyNRQC7GHKo8gDtL0UYwJspfU4z+BuMkrYGw9tqo2GhDZwaLkp12ldDuW6gt6PMb2zamCEOnWQxumqnf'
     '5bQe+rD2drMMWRxWM6BK3EdRqD83ZS9bj1wX3HLPxQsXmaPlNSz+RzZU99ONcVCX5s1y16Zhdct4iBbDkuVHLqriNjcXm0Oln1Z1Sc5UjbCr'
     'n6HzlX+edmPo34mTt5I9pOplAUW59fQHviwWQMPh1FtHDObuLJd+NHKrYi3aK3wbCSRAkQV+PZK+mrEpzy1SdRL245o3+D+lvrvrhP2kP8ee'
     '2Ng9VI3j7diBDvfn3dVL3UUQXYtEqQ63Y4gD6Pk3e8oizw=='),
    ('siliconflow-cn', 'SiliconFlow (China)', 'openai-completions', 'https://api.siliconflow.cn/v1',
     'eNqdVMtugzAQ/BfOLGAbDDkmjVpVpeojUS9RDyhxEqvEVEBUtV9f203Co+ahcPBaYsY7O7v2amVtGPssGPuAhLtzuV+o/ZvvILhNk2Jv2cjT'
     'n00iX4UyPzK9vNsr6yfhkOU79y5+hMAhFcWPgpDaiCAvxE3KyxcTrlqIEwEOZ5aNKUa+bwS3zv938jZJiwp9YLw8JgLSTOzWSenGMt4kJWDH'
     'G2A282CNnqhqpTYVWnmyTBT7rJSOPfADhwfshHCTbdilllNo1NJhdIfNzYxd3Oc8q7SSCfnPrNlNG3bTICC0qVCe5hpqo9bZhlPo6icFEsxg'
     'SoxJtKwWIQC/V1ADOhkP7ZFhxI/wxdwBomeF6o6dwpjGDdIqdfAWA8EzuBeF/Lkujb0weHvmLfdcfHCxG9lDRYuuzOZp00dy+zxFsGT5gYtj'
     'cZ25Y/lcrNNjwTMxvXdj6RFs1VU8PRcEad5f+ONdxM++SzZPxJqBTLlx1QJPiwUQ2l1+64iad23jAAdeOECvP1i+nOApzwc0dxr+iq5weYhU'
     'Kw+pO26SZsBG46FyuPuxPRNm1n6x6jrWRRuW/Qjrg0D0uzzMwSNI77+rYEfb'),
    ('sokkan', 'SOKKAN Router', 'openai-completions', 'https://router.sokkan.ch/v1',
     'eNqLjlYqLE/N0wcRxnoWukbmSUo6hsaGBuZGOsZG5mYWOiVFpalgIlYHRa2prrGleZJuoiFIh5GZkaGJCTYd+QWpeYmZ+ukFJbr5xcW6hkYG'
     '6BakJeYUQ9XHAgC+3Coi'),
    ('sparrowcodes', 'SparrowCodes', 'openai-completions', 'https://api.sparrowcodes.com/v1',
     'eNqVkct2gyAURf/FsYigqP/iyuA2uTGsIFAeSVe/vtpHUo01lQEwuGftzaFtE2/BOXOlEINJUl5xVpZpJURRpcFF/Nx2aZsYixok7WwgVcZI'
     'QOcgSVku8mGljDfjcQTl75HOmE4h7bCXWpKSgOuMHjNlI+pqCQI6nJyxck/3CuIByQnkORKRiTGW/0atyXmjnqg9gLzRGsM2ElFRw1aQsdE/'
     'x7xJML2kvewNufCsIkcF/jTvboo6IFqPeKY/F3IphzJuyW9awfKaz6KTV4EPG7+2yJplwfXPPcKLwqELtt7FOxnVVD9MFn+8ZjI/dxNfIaJk'
     'wFXB1ytqOm5FVs9BS4VP5q2Kfn187sX+63UroLx78ZzXgj9ydh8N9SpW'),
    ('stackit', 'STACKIT', 'openai-completions', 'https://api.openai-compat.model-serving.eu01.onstackit.cloud/v1',
     'eNptjsEKwjAQRP8l56zNbtTGo0UEoQe9eAk9xBCl0CaliYh/b2tAEHqZheHt8LRml5fzxRwSrjWQ3FSwJ6rg5GManzbB8awYJ1RCCI5bqdZ8'
     '6h2/my66hmsWBudNWzyGBCFGQBI3xlHizCvcUSa/Twv4jy5pibZhTM7Gou5Mb0CuJJTi3w0Ob2/61k4rlB3zyTvZsvkAk+BGBw=='),
    ('standardcompute', 'Standard Compute', 'openai-completions', 'https://api.stdcmpt.com/v1',
     'eNqdVElygzAQ/IvPDCBW5y0uH2QzBhXaIgnbldcHCK44xmzhIHToVmt6enQ47Kh0lVGanYMzp02BUFFWN5D66c4jYf95ab8602C/HL3DTjDr'
     'DOWUBcMOODUlQgJhx0v2aZ69443krJIS3aKe0ihbsVI7yIA3knbodAo9UlG6sYsad0aV6AoSCq6Rn8GFU1vNljOiaKNmCQWitoh18NjANfHJ'
     'r9I6A2hn+awDpVIlx6BEwSSD2N+vKObzhjLolg4u6B3CjzCavdTI5ws9cWyNJrO0L+gq4aIFxitK/3OvZfjz6a/AC+V24uAoP+28KItIkngk'
     'JmEeLXeuazeEe7Kg85baFwJhHpN58kSWZy147X46qHHmcDYCQilpK+VaB2smGNTx2sTk2zKctrPi0Cyk+IVgFd8C3/5MPB6jtfmKNrZuGI+1'
     'ac9B88YuvMOStaMaDH8QGxrW4v+b23/whpdxmnXvfTWqhuR5cONxFdZRWVBTnJXQzU+iV48C6WdWG7wyvE17dfwG4GopHQ=='),
    ('steadyrouter', 'SteadyRouter', 'openai-completions', 'https://api.steadyrouter.com/v1',
     'eNqNlElygzAQRe/CWq2yJtAlfAKXF7IRQzEIS5A4tw9jYRImFvTm1ddX92/dbl6cFyAw9xC59B8ijFwCimrb6P53Ry1U1eBjCsrVVnWoGFAq'
     'u7KKOpPvg69vXXIo1Hs+mvqUcP5HTxdpmQKH5Ce0JtZlh3MpAh/5QjB/g34q+zD77DNXTaghUo9cgwD60YIVu1lapJAxTKCyZtad6roLZeNz'
     'JhKVZk1rQuybGJpLjps7yjpTlro+1h1xUzXuhAlrMuA48JAYoLEsoFDrymmdwRdv/Ua5csmsyiRfv9qpgA3NZVjOsmdnTPZv1kVyobuzEf3a'
     'sDPopLqI+ho4RuwoXP3J9J9UpHI3U9e2R1f1huuHnKCcSrk5p40pLXUHjxT73rStq0vbDrN9VKCblIf4fqDH12dj4vdfibVUlA=='),
    ('stepfun', 'StepFun (China)', 'openai-completions', 'https://api.stepfun.com/v1',
     'eNqN0M0OgyAMB/B34UyNgKDvYjywWSMZEcKHe/1FcTHZzLIe/r38aFr6nsSEXufROBBwn3UidMnWlpi0jVhyoIWCJJTVe1ElpVA0hYx7nAR8'
     'wNXg8ycdEX1EfMDaVAwmq+N8etE1W/ueLar2bblUmznaFZWFAle1+PTltusHf1jmIOVwc7CaaNxCqOCt6o7cdynfNrwAtYBrfA=='),
    ('stepfun-ai', 'StepFun (Global)', 'openai-completions', 'https://api.stepfun.ai/v1',
     'eNqN0M0OgyAMB/B34UyNgqDvYjywWSMZEcKHe/1FcDHZXDIOfy6/Nm2HgYSITqVJW+BwX1QkdE3GlJiVCVhypIWCILSp86NSCC5p9AlznASc'
     'x03jc6es/UEnRBcQH7C1VQOzUWE5W/M+l3335lX3tkzI3RzfFRWFApM1//Rlt+uCP2xjISZ/s7DpoO1KKGed7I/Ms5SzjS+7fGuC'),
    ('stepfun-step-plan', 'StepFun Step Plan (China)', 'openai-completions', 'https://api.stepfun.com/step_plan/v1',
     'eNp9zsEKgzAMBuB36TkRNabzXcRDmRFlZRPb7vlHm42xIebw5/L9IcNgQpTNpWl9IOF1cdHAPXmvMTsfRHMEpcgGmroMWGayEPckJTKZRLYg'
     'csNnVzU4exeWr6e+y+unUG5SdfnYlm0273VEWSm2tqZ/rw8fF07s+AIpGU8f'),
    ('stepfun-ai-step-plan', 'StepFun Step Plan (Global)', 'openai-completions', 'https://api.stepfun.ai/step_plan/v1',
     'eNp9zsEKgzAMBuB36TkRNabzXcRDmRFlZRPb7vlHm42xIebw5/L9IcNgQpTNpWl9IOF1cdHAPXmvMTsfRHMEpcgGmroMWGayEPckJTKZRLYg'
     'csNnVzU4exeWr6e+y+unUG5SdfnYlm0273VEWSm2tqZ/rw8fF07s+AIpGU8f'),
    ('stepping-stone', 'stepping stone AG', 'openai-completions', 'https://llm.stoney-cloud.com/v1',
     'eNqFkDtvg0AQhP8L9S3cm3MJsRwhBZTIkhvk4iJfCApwiEdi5dfnMMQOjdPsTrGfZmfy3NOt6YaxB10G0SI/iS9AxR4ijOCQIkU2FA3daC7j'
     'iHLvW5dguyJ4fEpB+Ax2le7fPUQlJZz/Yivi5cs0wTSYr4CG8d3jkzFtb8zH9NTW6f2kD3y2ARwy4iFBOVUKMcUxxuhNV/2NL6wtKhMUpq41'
     'cGAkhnJwceR0jRgNpVobZodkm0TBvCAztR062wCD/eg6AUJxDBGht0qWtbb9k1EAEw5hMeye1ZWSQjC5dk7Lpkz1OUqCRUFKfeGIjZRY/ecD'
     'D/bk/svMebgWOpvMxGVOiG1N48os2gFs30+BXu9kOf4A746dJg=='),
    ('subconscious', 'Subconscious', 'anthropic-messages', 'https://api.subconscious.dev',
     'eNqLjlYqLk1Kzs8rTs7MLy3WT0lNLShOTc3WLTPRM9RNy0ksztDNTSxKLMnIz1PSMTUAAx1jCxMQVVJUmgomYnXQjEnPydU11TPGotXQ2NDA'
     '3EgnLTGnGKo3FgCIySr1'),
    ('submodel', 'submodel', 'openai-completions', 'https://llm.submodel.ai/v1',
     'eNqVkU9rwkAQxb/LnnfM7Oxuk6t/aBFaaLX0EjxEHeOibEI2RfDTm2gqCrG0lzdzmN+bBy9NxZq5DMw7yFw0afZ5u3/pgRIytojY6SbbB5Z1'
     '9c0LmYqiZN/c52UNRQigCJdCKq0wpp9xDxwzB0WVRy+vb2AGFp7fk/8BQ1f1A2dtiY8D+6gVDaTtCIZEI/jcOr9zPgeyGAtJT6SM6f94w4+L'
     'NVdgEmxcWqupD83Vqr7E7ky68ZcUV/5xiqtBbx8zBWgp+a2SBz0CajJ93OXh4gS6UpX8'),
    ('superbot-gg', 'superbot', 'openai-completions', 'https://api.superbot.gg/v1',
     'eNqLjlYqLi1ILUrKL1HSMTQAAx1DY0MDcyOdkqLSVDARq4NQpZuWWAxUaopDZSwA8U4Y0g=='),
    ('synthetic', 'Synthetic', 'openai-completions', 'https://api.synthetic.new/openai/v1',
     'eNqNkE1rwkAQhv9LzjvZz2zS3lrUUmxAW+hFPGzbNVmS7IZsiuCvd7R4qCJ6Gd6FfeaZmdUqqTePP9b20doGjKMTzB+H/KlSDrPWxBq44Coh'
     'mVCiKIjOMqnJOPzaY1mTY4suBB/rMGKHuesczCXSiyHcwHbGQRgq+vJWQpbKP98NZrm1nh6KTAsQ+XNChMYB1R0KleYnBX/Qmp0UG9PGf1Do'
     'rcdVqn6EECMegH0hIjnLxTXkqTO74GFWvtPpUJ0vfvF9rJ1vnK86843JRvrqmxbfIKB03qGNCcUYu+9w123rPa/NkcE='),
    ('synthorai', 'Synthorai', 'openai-completions', 'https://synthorai.io/v1',
     'eNqNkM0OgyAQhN/FM2tERO2zGA+krpWIaETs6xetqdofLQnsZfabGbLMuyphC4RKyNoCB+4RGsyH0DCdxtBbnJ+cZN6tGyD2KZhWTUL+U7hg'
     'Tas1DufcRd521vwZApTV4jjDU3catUDsDGINY+SalUqYavVnFxbS+I2rGuA+24RkNEhCUgplvmKh69sP5F69+4Dj+rVsJNSzfZTyJH7NfUhs'
     'pJbAXCXn7i6OEu/rUsw5267kD2col9k='),
    ('teamorouter', 'TeamoRouter', 'openai-completions', 'https://api.teamorouter.com/v1',
     'eNp9jssOwiAQRf+FNUMYhwr/QrogcaoNoLX4+nwtiRpi4yzmbu49Od6LOOYRIimEaT4Jidq4zm4/eZmvXF8vvdgxT4U5wpBCOQBqtMuiniRn'
     'lmgG+5ShU/QtIaG2GzmEVFawN/OWaJBt+3znIykHOTx+uOu2L2wV/gfunw8UTWA='),
    ('teapot-router', 'Teapot Router', 'openai-completions', 'https://api.teapotrouter.com/v1',
     'eNqLjlZKLyjRNdMz1C3Oz1HSMTQwNQACHUMjCxBVUlSaCiZidaAKdROLS4oS8SiMBQDJQxe9'),
    ('tencent-coding-plan', 'Tencent Coding Plan (China)', 'openai-completions', 'https://api.lkeap.cloud.tencent.com/coding/v3',
     'eNqLjlYqSdZNzk9J1c1JLEktLlHSMTQ2NDA30jE0M7Yw0UlLzClOhZCxsQBAWg4I'),
    ('tencent-token-plan', 'Tencent Token Plan', 'openai-completions', 'https://tokenhub.tencentmaas.com/plan/v3',
     'eNqNkktygzAQRO/CmsHS6IPuQnlBBdmoQIEyDolvHz4B2aAIs0Cb11J3z2RZVD44XOq8K6OYEq5EKmMpBJPx/falp985ziJrPo3Nf8ByKM21'
     '7Fqti1EwfTFKpJy/Kgqt207rCnqe0PkFoAPmVEzx8fCqTqt89fa/yJkLW+ruugXhGE/Oa21BJE/3UEZJiq/QUFmwrMpYAxUbYre3xpHL6ffO'
     'lpbc2wI5KvVGrYSmRw3ZBnpM5HbUvnhzB2zrJoDuoEtedxsKjqinZGNvQBRlu1R+yWmjPZD9zedgMuWDARKUREUxCjn5RrW/beDCwFwSvlXS'
     'ETVbxySFj6bQ0bLmvm1fNwsYEJfVt1RuCcPc8roaSta90d+hCs+/Eh9AhQ=='),
    ('tencent-token-plan-intl', 'Tencent Token Plan (International)', 'openai-completions', 'https://tokenhub-intl.tencentcloudmaas.com/plan/v3',
     'eNqFkcGSgjAQRP+Fc4Y1ySTmXygPVDlKCqKUUdz9e6NUjEAWOZBL98zrnqoqmj+EQ1f7pmB8g0ZtNdNKSc2ulxu9fjtWFc6erKt/wSE09tj4'
     'nmj/NLw+JrTgiFPHnqj3RC0MWPJxA/AgSy5p8PlkXT9v+5vtf1OCW0fyV+pBJU0m57FzoMqPOVzyzVZMRaGy1bJa6yy0MsTuL+ekjG+eXcaW'
     '0m4lUBgz17szDKLU86PlQMc0cj43J10WP2DEnzR/qDu/iPol5MghFgTTWamKNC5XwbgzVFDEK+eOHVUmpKDB0n2NcfcAuUjiOg=='),
    ('tencent-tokenhub', 'Tencent TokenHub', 'openai-completions', 'https://tokenhub.tencentmaas.com/v1',
     'eNqNU83WgiAUfBfXYvIr7+Jp4UlKjpKeLL98+8/EQpIQFrCZucydOzfPo2ok4NwUfRXFMCWcZixmlGIW328PMV/HOI9qqSSocYK+se/XQit5'
     'lap4AkVAJS9V3wlRvijziRFDkBCbUQrR9ULUYCAJ1H8AOMEMC3Pyepysw4f+UfebZMT5JfV30QFqMA5XLo0CNFnVgRimGbJBk8FB1kLQ3Vrb'
     'L4/FFit0HPjtrVFMEUGcBwwjhdmer6oFA0rYJiIOUwzYlu+AapOxrvr0e61nNtUUgxR/3tm5mhSn9tqqMSx0K6KfYDXg179AN6Bz0fROBXNm'
     'Ug7xRoKbcvji7tCWlO3kqxonBKJsFoz4toxuC+20pT9DSQZObSnWm7Csp2tLbZIXatbA9LMT/2CLpiQHyeTrbP6y9PgPJJuh7g=='),
    ('tensorx', 'TensorX', 'openai-completions', 'https://api.tensorx.ai/v1',
     'eNqVUMsWgiAU/BfXXOQCin2LpwUWFUcRS3ucvr6XWVrpaXOHxQzzSNNgaUxVG5OHzwccJEVYFbreAHKUAUEmk0jFJJaMMdLs9uZ+5iQNtkdT'
     'hrcjQUQZaJGN0sfMXkKR/KcEZKjG5V1OQZNWVJpTExAeXyvKb1nPoG24LhxEVAwTTtCHxJUu6h9ZuMq6ECiQKT7dG6qdB5bgXz5UNqBnUTao'
     '3Jd8dXvMxZTAj437aud9WW98cx0it85C/hbwib8242/UxwwTf3OqYOGXpuvTQs/A2dI6fQpbBCc+bF78+QXRWerj'),
    ('tenstorrent', 'Tenstorrent', 'openai-completions', 'https://console.tenstorrent.com/v1',
     'eNqLjlbyzczL9E2scPTUh7J0fY31DHXdchKLM5R0DA3AQMfUyMTIwkInLTGnOFWnpKg0NVYnWqkqMVM3vyhd393HV9dUzximx8jMCKTF0Bik'
     'GawYriOwPDVPH0QY61noGpk7gRUbmpjomJmaGpuhqkUzHeQWExMTC4jB5kbIbokFAM79OXw='),
    ('the-grid-ai', 'The Grid AI', 'openai-completions', 'https://api.thegrid.ai/v1',
     'eNqNkcEKhCAQht+ls0GamT1LdHBzNiStSIP27beMDaRo9TKXb775Z6zrpNMm1cKBdQnCGeVFyRDOcVYS9BbaAnLzAg2qk9fHgRRDC+k0j2cL'
     'YQRTet/RgVGDCnCc+YdYUeTMgyfdarFISMdpsRccE76XgJcAkwXob/05p3sJ8/TKqMuuFc1LzEN1N7nUjjoqxr6iEeuFLTC5JnCwui2vMrCB'
     'FWMZv7+c5zbr82hPWScGKWaZ/JDjtKFPdDBEDT7AKGc7br8VT/7dxlPREZ91zRfUZd5a'),
    ('therouter', 'TheRouter', 'openai-completions', 'https://api.therouter.ai/v1',
     'eNpNyjEOgCAMAMC/MBcVRINvIQwNVm1EIAr/N27efM4JTPW4c+HQh4htJXkgn02abhKghw9YtWiodyPYMD7kwYlcKCH3e6nSZHlxYgFK22+r'
     'ebTm3/0LjoIgAg=='),
    ('thinkingmachines', 'Thinking Machines', 'anthropic-messages', 'https://tinker.thinkingmachines.dev/services/tinker-prod/anthropic/api',
     'eNq1VE1vgkAQ/S+cGWB3+VBvEmNj/EgbEy/GA60rbIRdAtgm/fVdLLalQVywvewMyczbN7Pvsd1qe0rTnNIjBMycyHxd5hvbQDCNgzwChJE9'
     'SumhGGFXpramf8ZLOARxTvUiO9GdvtWe3ig3y8MG4vgwJv49vZruOg5xq7NeXUSMHxkPk+BFZjQ3Z/wYy2/AsGSc1a9Flj1wvAtQCaGK07d3'
     'nQRx/N1cDdypu3mEJqRECJ5HopBPOGcJgzmRz/eYCfXd31SBhTx1NP7K9iwwV5vZZDaGFU1EkQkOxHBgfUppBpuF1JUl3xhhH/wpcv8Tu01F'
     'N+ZWp/UeMBBZaD4sluAYpGv7l/aJMQDstSr/d21vkn+y9AULo4KXsiXW2bQ3d94ZTJ3nVUtVdvxJSs2LDU6sE2g3IjYq9oggy8PSxud4CXX2'
     'Td2aTrDnDqrzqhBclV9mU/39Gqhsp+65TkC9LOSArbqIsrTnHUP1O8jQK2fyenSokxMp5VI6YVqAyPNyj89t6mkoV5Tq7gM59m2U'),
    ('tinfoil', 'Tinfoil', 'openai-completions', 'https://inference.tinfoil.sh/v1',
     'eNqFkMsOgyAURP+FNTfhpfAvxsVtREsANaL9/qK10Tam3czqzElmqoo01o7JWg8PBRzagOkOXHBFKGfKFLqk0ijGGJ2nxW5R04q43gfXdyAg'
     'RQyB0EIoYQwVZa6qT9a76MDLbB+n4dBeoV2IUIA8IC4504K2GNKJsjGiAslv5G2RQpfmyzXOMKQECVvbLTg1eRbLjV15bd47/8kQMKIECfpM'
     'CrM+9SK3XNGLh3+cWz8BhbB1FQ=='),
    ('toapis', 'ToAPIs', 'openai-completions', 'https://toapis.com/v1',
     'eNqLjlZKLyjRNdUz0y1JLSpKVNIxNDA1AAIdQyMLEFVSVJoKJmJ1EEqL83OIU5hTmofPyFgA4nYj7g=='),
    ('tokenharbor', 'Token Harbor', 'openai-completions', 'https://tokenharbor.ai/v1',
     'eNqdWMt2qzAM/JesEQcbG9L7KzldmMZJOJhHDaTt31/zTKHEFukiq5EiyTMjpafToW6TT6jFXRQNEJ8fPEbeWBgwj9BjEAReo1vZf7x7p8OH'
     'Eu1ZQl0WhWyA+9HBI0H/Z4OXVVu7wWcpq1rKDO7MJ3BRor4BoYRBqxotLqJuunh25HG0L/71UHvUtWog8kMw6bXooPxpbwvoXNBzfN7WEmSe'
     'SG3ehNjL+PySBYOQJyDCxFGxzNMiBQaFLIvHa0Sch5EFORf8HN73R9H9LfA4aF2qHYkN2g4cppaLbzsp5zncfs66vErk1D6EThwTHrVxEYmS'
     'RhwUpaQZvXoSO4fspEiLTKXFFczQcqGUg0EqN18fDhr5BiWvQtnL6HOHD1kF5O1PwEWoev2GBBqpd5BpxNuhWZqnkHXVVLp0jM+8pKEH5HPt'
     'L9hXQOIXnMdEvWpaXSjSL2eyCn11cLWn0ldZnHs/Cux5R6reRJq1hivcNebOAhQoU4UElOMSpBcsmXfwaGQsnXkhjaPjE8o5bWO9AJ3d5SXc'
     'qR89GOToDtnbcrM6qhgSq7bAWC16BtN3I6zoUQBm9y1n9u+ipbQP7hExqtoyY11mwHyjSm4pd2Fyu2W/W7aIFocJYtclfg8PHhD6x7XFPXOB'
     'uhI6AwIhygSmfUXsQ+yW8UYNzrdBQrescKX/AWo8wrKXpippnKCOhtCP14TYuhkGRkZWRv4e/XAq2O/BrkznbbPQ8Q4oRvDTBCIEr8aljEg7'
     'IjFkilEMqfofMZjLYYI63XEC4ux2QiLPnLnYHXjk4TzQkFtpuNp+GPntumvxJGT+EceCLRVsyRpD1F/W/YRdy8x/8LPRI4O2jtQlelp9HLch'
     '+eaG3J5Hb3PjzbS1DaaUiO016JZ2JjcmdJocwfwOIZ1h05hTWyfc1cmS1cz1f4rlxUo5oeuuhir6z+WLhr0cBlDELG+vCQScHmfwn5v1/T/A'
     '7SOi'),
    ('tokengo', 'TokenGo', 'openai-completions', 'https://api.tokengo.com/v1',
     'eNqVUUkSgyAQ/ItnUBnWvMXygBWMlKKJmqXy+iilprKYhcM0h+4eukmS4Iq1jXaVwzykOK90VwSIxP4gQkksAfXt0fiRokf+CzPXVXenuqap'
     'u6LpB0FpncWlFzDFpVhwzRu+eG+N2XfGlNF8wSf2/Hyq2Ag/CPdt80X2kgVCESAQQBibYS0LGYgxSA7voxzOpo7GQUOO6UZmWBOZLeaCc7ra'
     '02dnZ2vr9CWaEDsIvYKpP2ql/i9AjZ2I3wqlY+TJX5HNw5L0BpQcuuI='),
    ('tokenify', 'Tokenify', 'openai-completions', 'https://api.tokenify.dev/v1',
     'eNqLjlZKSU0tKE5NzdaHMXTLTPQMddNyEoszlHQMDcBAx9jCBESVFJWmgolYnWilKt3ETP30nFxdUz1jdPWGxoYG5kao6rHZpFtQlI9hS1pi'
     'TjEBbdidh6oRyX1GGC5DUhoLADQ6Ty0='),
    ('tokenlab', 'TokenLab', 'openai-completions', 'https://api.tokenlab.sh/v1',
     'eNqLjlZKL8rP1jXRMzLQzcvP0y1KTSzOz8vMS1fSMTQAAx1jMFlSVJqqk5aYU5waGwsAxGoQgw=='),
    ('tokenrouter', 'TokenRouter', 'openai-completions', 'https://api.tokenrouter.com/v1',
     'eNqLjlaq0k3M1E/PydU11TPWTStKTVXSMTQAAx1DY0MDcyOdtMSc4lSdkqLS1NhYAFgEDiE='),
    ('tokenwatt', 'TokenWatt', 'openai-completions', 'https://api.tokenwatt.io/v1',
     'eNqLjlYqLE/N0wcRxnoWukbmSUo6RmZGhiYmOmampsZmOmmJOcWpOiVFpamxsQA8Wg2i'),
    ('trustedrouter', 'TrustedRouter', 'openai-completions', 'https://api.trustedrouter.com/v1',
     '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'
     'kng9Ny/A1vflq8ir2t521v/8C4s+Rvo='),
    ('trustedtokens', 'TrustedTokens', 'openai-completions', 'https://api.trustedtokens.eu/v1',
     'eNptUsluwjAQ/ZecM0m8ZOmRFEGRALUFcUEcXDCJRWJHiWnVfn2dsASj+DAzluYtM/Z26xw4rxrOT8CEPzb1qq031EMwKViTA8KIOi4KuuOS'
     'hLZJ12fehZ27deS3OAjmLzez8WwES14qXSsJxAthda54DZu5YQlSGCGcOi6ODCN1E/SCbZ4/JkDVmT+dLyD0yEW/l0YEBfET5OOHS78NxEsA'
     'xz37UPMTv+klj8RHVjSDzBGQ0JgnKUzek7tCFIYksgUypbKC+xkvSwYUcGRQNAWh7yCC4yixQari0qw+qzSopmkX9eXcLA060zLTfJ/3j7Ve'
     'TuETrTG85qLkNXOu3i7RBrOzVg8rvebOUNdojU7twVFAkzCObrNYU+hcyJOQWcn2puKNP5OnwtwBw0JI0YMH1qa53HOp/bdfCsfuz1lyz4jd'
     'P2aeyu4='),
    ('umans-ai', 'Umans AI', 'openai-completions', 'https://api.code.umans.ai/v1',
     'eNqLjlYqzU3MK9ZNSU0tKE5NzdYtM9Ez1E3LSSzOUNIxNDCxMDU30zG2NDYyNNUpKSpNBROxOjBt6AqNzM0ssKlLzk9JLSLGwNSi9HyEOkNj'
     'QwNzQ520xJxidIXpObm6pnomGGqxmJmdmZupm20M9FdBUT4eDbEAfzJRPA=='),
    ('umans-ai-coding-plan', 'Umans AI Coding Plan', 'openai-completions', 'https://api.code.umans.ai/v1',
     'eNqLjlYqzU3MK9ZNSU0tKE5NzdYtM9Ez1E3LSSzOUNIxNDCxMDU30zG2NDYyNNUpKSpNBROxOjBt6AqNzM0ssKlLzk9JLSLGwNSi9HyEOkNj'
     'QwNzQ520xJxidIXpObm6pnomGGqxmJmdmZupm20M9FdBUT4eDbEAfzJRPA=='),
    ('uncensuredai', 'UncensuredAI', 'openai-completions', 'https://uncensuredai.com/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzO0E1MysksSS1KLElNUdIxNAADHUNjQwNzI520xJziVJ2SotLUWJ1opfScXF1TPWPs+kwsTM3NYPpA'
     'OjC04dOAZFEsAF69M+Y='),
    ('unorouter', 'UnoRouter', 'openai-completions', 'https://api.unorouter.com/v1',
     'eNp1kE1ygzAMhe/C2mL8J+P2KkwWphGJBxsYY3L+OhQmZdJqIW3ekz69tq2+gluvBMs0jpQBKyb4VkxI+xw5rbS1C2urkeKU0zSCgjXk5ACR'
     'd+AQu88+Eb2ZexeWl/tG0Y8eVI3QB7fcn3JtsTHMICpzPnUlmheiAR4a5jS9Viur/1g9F/Z6o8d/6QcfPQyyNhWTRgqtj3FSFcroQIMSHfi8'
     '/7ULlWyMPcv3/O7OD2txIUgusbCKYvoBNvqN5BYi6COGIzoleCPZh1Vc//7u8g3Uf3qE'),
    ('unrestricted', 'Unrestricted', 'openai-completions', 'https://api.unrestricted.sh/v1',
     'eNqNzjEOgzAMheG7ZI4RxnHCXSKGAKaVmqZASrk+EmIBMXR526f/ea96kTGLvOBnCoQhhvwErNDAkjpJ+TNLrzSWpmZntWUmq7/zIvs02qtp'
     'lWSAuIVA7b/oEd/ABR25O0SVs/UZ3T4t0V1LQ4j5UM0GwIlE4g=='),
    ('uplinkswitch', 'UplinkSwitch', 'openai-completions', 'https://api.uplinkswitch.com/v1',
     'eNqN0EEOgyAQBdC7uGYIiIPcxbggLVoiSiOY9PjVksaFRGXBbF4+/GmaojejnSxUoOfeTwXhrFJYSyIRhSRxXszvaslK3xEk5RC82xyy9RBe'
     'qm0cIbhl0nfczTgd4nyVl7oIqqBzOrzO27gRkIpdspQrOKvLLD2gTruQeR1TJjgbzekXBjtaGMRu/vNQHyle72hr8/BP8ylIxfKy/QIEq45A'),
    ('upstage', 'Upstage', 'openai-completions', 'https://api.upstage.ai/v1/solar',
     'eNqLjlYqzs9JLNLNzczL1DXRNVXSMTUyMbKw0DE0NjQwN9JJS8wpTtUpKSpNjdVBVmtCjMKConx86mIBNPYldw=='),
    ('vancine', 'Vancine', 'openai-completions', 'https://vancine.com/v1',
     'eNqLjlZKSU0tKE5NzdYtM9Ez1E3LSSzOUNIxNAADHWMLExBVUlSaCiZidaKVMipNdAuKUssyU8tBCk0sTM3NdMxMTY3NdNISc4oRCgvLU/OM'
     '9SzQzTQ0NjQwN0I1Mz0nV9dUz5gEpRiKsNudm1iB37jszNxM3WxjhE9gNEJVLAAo6lRk'),
    ('verda', 'Verda', 'openai-completions', 'https://inference.verda.com/v1',
     'eNqLjlZKSU0tKE5NzdY10TXUTctJLM7QNTQyNFHSMTQwsTA1N9MxNDY0MDfSKSkqTQUTsTrRSuk5ubqmugQUZWfmZupmGwONLSjKx68UmyMM'
     'DM0RmowtjY0MzZA0xQIAYPA1Kg=='),
    ('vispark', 'Vispark', 'openai-completions', 'https://api.lab.vispark.in/v1',
     'eNqLjlYqyywuSCzK1gfSmfl5usW5iTk5SjqGBmCgY2ZqamymU1JUmgomYnUwNOQkFqWnkqIhNzUlszQXt45YAEHdMCQ='),
    ('vivgrid', 'Vivgrid', 'openai-responses', 'https://api.vivgrid.com/v1',
     'eNqNkM0OwiAMgN+FMyVSV+RdyA4zQUM21PCz51em0YtL6aG9fPmSfs6JWLMHH88+gVZaSH0YLJ2MJBzQWllS9dsapRPXRwGjEKZc0tTQbaRG'
     '285fNN+XHlBD8entJBb9OBkQlnrrEfK6Naxwef38ewTJ7Mi+afZ1c4gB5iOfhZTpzdLQriwNZMKMT9tMlz4='),
    ('volcengine', 'Volcengine Ark', 'openai-completions', 'https://ark.cn-beijing.volces.com/api/v3',
     'eNqdk8mOgzAQRP+Fcyy528aQb0E5EOIQi8URmzTz9QM2Aw7JsMzFXPwoV1V3FHmZKhTJGEFyz+P6QVAAIngnoDz0AzF9m6qV5ricIi/R37In'
     'kDRtddWGAX9mUCBw/orcdHuNNamlvB0lpXz2WEY6TsB5JfCZY2eGILY5mehSF1+7+DQviE/4cBeQOYkwoAG+3v1NEcizMq4o8o0MN55HIThu'
     'bxf3UgSQXDV9l4Ke/9dDz9E9ObKZCDFcT9NVGvJMY4MBexO6x3n9mbNqlgwYbJGLUGyLOzJxuOQRV3HSyGoghfFovTEMRLhewqhnqFFne4lg'
     'WqJDoOx03qkyXXdmW0Pzc3ekRk9/x+fE4PeLs4zBguZ8d0SnaeSOoY8jsuAKVapN7vIDSKlrOA=='),
    ('volcengine-coding-plan', 'Volcengine Ark Coding Plan', 'openai-completions', 'https://ark.cn-beijing.volces.com/api/coding/v3',
     'eNqVkkkOgzAMRe/CGiOcMLRnQSwYDI0IBDFJ7emLSilEtFA2yeY96fvbQWAUohRQcItBJqP2ZphoOxfX9z5/1/T0ekIzMBL1IGAj3PVNrBaY'
     'eQwdR2dT1ceRgpYo/Vshqke+gMGxcAoElKhKlfdF5FfO0DsUTwuAY6B9K5cluNYKQo62z3RobhShbtRBn3pHCFJ0tF/RFIFvtvUlyGpGPcp7'
     'tCyS7e8omnG0XxqUHESVn7kIG0pRCWMmNxOET0roxpE='),
    ('vultr', 'Vultr', 'openai-completions', 'https://api.vultrinference.com/v1',
     'eNqFkEsSgjAQRO/CmqGSTBK4C+UilANSkokGRI9viR9U/Gxm9fp115Rlsj8Sa0BTgcMqSaXQhcltqqySWqdDPNB0VmmZ+NYHGFVmoe5cv4HY'
     'zbxEKXL1jd/F8JdeE+16oi2MOpPXhjmAhRZCvAYuyzErbmOYTkNyn/3J33QeTIbv5h/oAqpd1y/7VV79LGbyYYiBAYEdBwieW0AxPRwiuT5w'
     'y81DYY1B+2RYnQHdqnui'),
    ('wafer.ai', 'Wafer', 'openai-completions', 'https://pass.wafer.ai/v1',
     'eNqVkD0PgjAURf8Lcx957Su0jhI/BjTRGF2IA0NVIooBjX9fIiRSxRqXTvfed3qSxBsZc1kZc4SN9DlM8rQ6ABdceoyj1IEKGWmJiOxa3szz'
     '2bLEW97NWQIFEQwp8pgI64ZknDgqwXZpXr2i43JfvMZ6I9PZHAK/c7Lds1NxdsogpppyURawXn2MWoRW2h3tVYBcuRX0tNyF5pf0HuWDMET9'
     'qZd8DUJ15Ar8NvlDb4fUltFSfk83LlBR/cG0uv5otsrdshtk8QdyCyEFue5vH5YYxog='),
    ('wallaby', 'Wallaby', 'openai-completions', 'https://api.wallabytoken.com/v1',
     'eNqLjlbKzc/PK87IL0nM1M/OzM3UzTbWM9QtKMrXzchMzyguSE1NUdIxNDCxMDU3g9MlRaWpYCJWB7cBJGvDpyEWADvuNXY='),
    ('wally', 'Wally', 'openai-completions', 'https://inference.runanywhere.ai/v1',
     'eNqFkF0KwjAQBu/S52zJNn+9S+lDwI2GJFqaVjy+CiI1hPg+w86309SdiJZMFOAuewQXbb4AcjQdQy5HZTTTSgnNnI2Z2LbuNLO65WzeSuvN'
     't6Qmf44JVC9KEgVyMxRBX/YnoooeMj7l3Ahs7w0+eQiimZv81Sf7gPTC1CCH0fy/v6y36t8OxvwExBF86A=='),
    ('watt', 'Watt Cloud', 'openai-completions', 'https://api.watt-cloud.com/v1',
     'eNqNkUtPwkAUhf9L13Ob+5jpjEvBqAk00Zi4ISyaMMYJCKTIw39vlVZabCmbuZvvnnvOmckkuvN+/eL9HF51THC/yDbvQEg2UoTaGZsocRoR'
     '1We+9b/PVLVuXV54/NKwzv0u+P0JJCG0rN6yxeZEPoxTMLGci5ZsQ7REewRrXst8aIX+2W0ujcJHgFFdupwtBrjHwFGLYwvD1cxHii1JgooT'
     'Jq2bgmlYhjQ7QFpcNqzZuWp01d9RfncFT/mqhz6mKhpiZGu4PdTz3i8lNkDMA7glHERVoMQYOeupgsUUrFyFsr1O8cb+nL8MVx9g/ronh8z1'
     '7qff15bXtw=='),
    ('xiaomi', 'Xiaomi', 'openai-completions', 'https://api.xiaomimimo.com/v1',
     'eNqLjlbKzczN1y0z0jPTTctJLM5Q0jE0MLEwNTfTMTQ2NDA30ikpKk0FE7E6yIoLivJ1S3NKihKLC1JTU0jQhUdpLAAI9irK'),
    ('xiaomi-token-plan-cn', 'Xiaomi Token Plan (China)', 'openai-completions', 'https://token-plan-cn.xiaomimimo.com/v1',
     'eNqLjlbKzczN1y0z0jPTTctJLM5Q0jE0MLEwNTfTMTQ2NDA30ikpKk0FE7E6yIoLivJ1S3NKihKLC1JTU0jQhUdpLAAI9irK'),
    ('xiaomi-token-plan-ams', 'Xiaomi Token Plan (Europe)', 'openai-completions', 'https://token-plan-ams.xiaomimimo.com/v1',
     'eNqLjlbKzczN1y0z0jPTTctJLM5Q0jE0MLEwNTfTMTQ2NDA30ikpKk0FE7E6yIoLivJ1S3NKihKLC1JTU0jQhUdpLAAI9irK'),
    ('xiaomi-token-plan-sgp', 'Xiaomi Token Plan (Singapore)', 'openai-completions', 'https://token-plan-sgp.xiaomimimo.com/v1',
     'eNqLjlbKzczN1y0z0jPTTctJLM5Q0jE0MLEwNTfTMTQ2NDA30ikpKk0FE7E6yIoLivJ1S3NKihKLC1JTU0jQhUdpLAAI9irK'),
    ('xpersona', 'Xpersona', 'openai-completions', 'https://www.xpersona.co/v1',
     'eNqNkM8OgyAMh9+FMzUo4HwX44FpVTIGhj/JHn9oTDzJ1kN7+dr8+vU9WbYIsmohoveKUP5oGGO0brp9RJ/waAO9yODMP1yRGY1KE8KsngZB'
     'Elqzo0qs21IAAR2hzT274FtbDbySMBsV1vLlz4Y+OKtg9ho9WhjdhP7a4Z24+e6ILFlZgYA9TM77y5UoXzsF5KQWY1bQFhWc9Kr0K2VY3sPD'
     'F5gskyg='),
    ('zai', 'Z.AI', 'openai-completions', 'https://api.z.ai/api/paas/v4',
     'eNqV0ksOgyAQANC7sGYMM3x7lsYFJmqb0jTxF49fS2MXSiqymA2P+QDXK2vDE3ShGEcRF0eJwhIfurGOoeQrktAE399mCHXrw5kTJ2wW3aHG'
     'h36rKEsh4yTIavqDJhjGrnpt5b6ztEtkPCaqsOuFZNM5y+YgM7F1W5I1bj/rx/xe7EjmlNRLSaO1NByNdCqVR28KXpwUKp0sx4C/d8cOJFUg'
     'FCpAco/Fk4tfKjb59TGW5RuBpO09'),
    ('zai-coding-plan', 'Z.AI Coding Plan', 'openai-completions', 'https://api.z.ai/api/coding/paas/v4',
     'eNqLjlZKz8nVNdUzUdIxNAADHUNjQwNzI52SotJUMBGrA1NkrJuWk1icQZRSDEVpiTnFUFWxAHitIKI='),
    ('zeldoc', 'Zeldoc', 'openai-completions', 'https://api.zeldoc.ai/v1',
     'eNqLjlaqSkktU9IxNAADHUNjQwNzI52SotJUMBEbCwCqzAod'),
    ('zenifra', 'Zenifra', 'openai-completions', 'https://ai.zenifra.com/v1',
     'eNqVkcsOgjAURP+FdYttb5/fQlgQKUooD0HU+PUKpGIiInbRbu6ZuTONouBuqzxrk93paisINc5c0h0DRMl4EAVKFEPntrfjFaMZSa1tOmsL'
     'fOG4aesZAgOMSpQlrvukvFGZ3P63GbfDRAHd6FbkZY4LGKa5Fkq+3kWrgyuxCNnb9LTXmjYLFd7XqQ0QYwYGRoLmy/pTdoUb13fbwntiqa21'
     'fqX/SGOoJhpJIWA19LNQRpjiYpv6lOC3uO9IfK0nfgD/1MQW'),
    ('zenmux', 'ZenMux', 'openai-completions', 'https://zenmux.ai/api/v1',
     'eNqdVduyojAQ/BeeCZdAovst1nmIhxFTAmFJ8Lj79cslaLgk6Folw0N3JtPTM5xOnqihYjzMa4UokqLw/DgiUffzY3zsg2paGB5f/sl7cCZK'
     'Hpa8FOiOA4rqRvSM9EgO1I+TODrgOeMv6k8vSkSCBF0KJq+PnhBZU2QAtQS4hdMLuqdBPFJfzOSYrpizUphUDXMXs76a+2YmfoW8sEIaOg3Q'
     'RtxQGlDPJyNUh9mhpRCVvArV4W+85OiWGHrqaKuSdA1Q0OzVuWDsNnmBL9pqJ4FZLXFWa0iIdyRcCYODA/oWGaArz6+yBsg8H1Mcp+kU3MJO'
     'fCfr9w9UYf9IOnRdtNK45Ya7pYL60lZhH1FP0TbChPYUHewZSmZMA03XKuRC5AWEOZS84l0G8jLq6A1KSLJwyJKjhwcVXIGTqBv/fWUKFUyB'
     'VJ6ffjapljmdF7VJ1JvEQZv5kkyEN31M3NgNt1BtlGgKVs+b2yByuz7uDo3wgeBt07+Qd6Ta5iyWcJuV6MKsNHXcYvto+wbD6MJ6L+CpO68S'
     'B9I2HlWiQg0wKSpe5W62UYnhcKwlxWtJ1x7v7ND94c7hZzT5IENncmIVjeyLdv6jIGPVN4SZaM9MoM6uGcJBpKdJ75Ct3WCn6i00LocEf5C0'
     'r/Y/kw7jopkbOV/umDq17YvFxiPbG8/i6nTakOjSALw5Ck/Sw03YLj0Oji6pzSzuwheO03W84zgjB70vk9iRT2U/wj+V/WRtJ8PXeMS+reye'
     'i83LuaU1kOR5j19uI5HutXGC5w3Dk1WNz6ClXxainfP1D3HvYmY='),
    ('zerogpu', 'ZeroGPU', 'openai-completions', 'https://api.zerogpu.ai/v1',
     'eNp1kMtywjAMRf/Fa4uRLL/6LRkWDjhtpo5J6wC/j2OgHTLtSgsf36ujrhPHGOcS4ydc9I5gSKF8CEmovXFWWmPYyiGkEuXyfY572Yn3NIHZ'
     '8RZl5axv0C85L5W0kM45CKmcQkRJyq/jBfy6xswVZNND4L6yVpHWkix7/VemhhzySUiN+F/mCp5KAVJYA4kJnXqOV6HWDoytG4bZi4fMvX5j'
     'X2PXQ01jHpu828g3fCVTClMArqzvYcylvh4WGEJZftbx9PZc5v5tfwPExnR2'),
    ('zhipuai-coding-plan', 'Zhipu AI Coding Plan', 'openai-completions', 'https://open.bigmodel.cn/api/coding/paas/v4',
     'eNqLjlZKz8nVNdUzUdIxNAADHUNjQwNzI52SotJUMBGrA1NkrJuWk1icQZRSDEVpiTnFUFWxAHitIKI='),
    ('zro', 'Zro', 'openai-completions', 'https://zro.moonmath.ai/v1',
     'eNqLjlZKyc/JqTTSLU5NLi3KLKlU0jE0MLEwNTfTMTQ2NDAw0ElLzClO1SkpKk2N1YGqNsSi2swEi+LU1ILi1NRs3TITPUPdtJzE4gx0DSCl'
     'cPXpObm6pnrG2FWiGg1Vis+1sQAw8EHB'),
)
