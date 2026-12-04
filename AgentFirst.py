#第一个智能体，功能就是给大模型发送一个问题，你是谁？让大模型回答下
#vscode中 同时按下 ctrl +shift +p 选中 选择Python解释器，然后选择自己的创建的虚拟环境
from agents import Agent,OpenAIChatCompletionsModel,Runner,set_tracing_disabled,function_tool
from openai import AsyncOpenAI
from dotenv import load_dotenv
from pydantic import BaseModel
import os
import asyncio
import requests
#我们再开发过程中要用到api key 这些关键信息，以及配置薪资。再python工程化的标准中
#会建立.env文件存放这些信息

load_dotenv()
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
MODEL_NAME = os.getenv("MODEL_NAME")
AMAP_KEY = os.getenv("AMAP_KEY")


def _weather_info(value):
    message = str(value or "未知错误")[:120]
    return message.replace(AMAP_KEY, "[hidden]") if AMAP_KEY else message

#关闭 SDK 默认的链路追踪：它默认会把数据发往 openai 官方，国内中转服务用不上，会刷 warning
set_tracing_disabled(True)

#工具函数的返回结构：给模型看的数据要是明确的结构化类型，不能是随手拼的字符串
class Weather(BaseModel):
    city: str          #城市
    date: str          #发布时间
    weather_info: str  #天气现象
    temperature: str   #温度

#设计一个函数来查询天气
#@function_tool 会把这个普通函数包装成模型可以调用的工具，
#函数下面第一段字符串（docstring）就是工具的说明书 —— 模型靠它判断什么时候该调用，
#所以这段说明必须写，不写模型就不知道有查天气的能力
@function_tool
def SearchWeather(city: str, address: str = "") -> Weather:
    """查询指定城市的实时天气。当用户询问某地天气时调用。

    Args:
        city: 城市名称，例如 泉州、北京市
        address: 更具体的地址，可选，例如 泉州市丰泽区
    """
    if not AMAP_KEY:
        raise ValueError("未配置 AMAP_KEY，请在 .env 中填入高德地图 Web 服务 Key")

    #使用高德地图的获取地理编码
    url = "https://restapi.amap.com/v3/geocode/geo?parameters"
    req_params = {
        "key": AMAP_KEY,
        "city": address,
        "address": city,
        "output": "JSON"
    }
    try:
        #网络请求放进 try 里面，否则断网 / 超时的时候异常会直接抛出脚本
        from travel_tools import _map_get_json
        res = _map_get_json(url, req_params, timeout=5)
        if res.get("status") == "1" and res.get("geocodes"):
            adcode = res["geocodes"][0]["adcode"]
            #使用高德地图的天气查询接口
            weather_url = "https://restapi.amap.com/v3/weather/weatherInfo"
            weather_params = {
                "key": AMAP_KEY,
                "city": adcode,
                "extensions": "base",
                "output": "JSON"
            }
            weather_res = _map_get_json(weather_url, weather_params, timeout=5)
            if weather_res.get("status") == "1" and weather_res.get("lives"):
                live_weather = weather_res["lives"][0]
                return Weather(
                    city=live_weather["city"],
                    date=live_weather["reporttime"],
                    weather_info=live_weather["weather"],
                    temperature=live_weather["temperature"]
                )
            else:
                raise ValueError(f"获取天气信息失败: {_weather_info(weather_res.get('info'))}")
        else:
            #这里原本没有 else，地理编码查不到时函数会返回 None，模型收到一个空结果
            raise ValueError(f"获取城市地理编码失败: {_weather_info(res.get('info'))}")
    except requests.RequestException as e:
        raise ValueError("天气服务连接失败或超时") from e
    except Exception as e:
        #原来这里是 return，返回的是一个异常对象而不是错误信息，模型看不懂；
        #raise 出去 SDK 会捕获并转成文字交给模型
        raise ValueError(f"查询天气失败: {str(e)}")

#使用openai-agent框架来创建智能体
client = AsyncOpenAI(api_key=DEEPSEEK_API_KEY,base_url=DEEPSEEK_BASE_URL,max_retries=0)
main_agent = Agent(
    name='main_agent',
    instructions='你是一个简洁友好的中文助手。用户问天气时，调用 SearchWeather 工具获取实时数据再回答。',
    #注册工具：不加这一行，上面写的 SearchWeather 模型永远看不到
    tools=[SearchWeather],
    model=OpenAIChatCompletionsModel(model=MODEL_NAME,openai_client=client)
)

async def LLM_Chat():
    print("第一轮对话:你是谁？ ")
    result = await Runner.run(main_agent,"你是谁？ ")
    print(result.final_output)
    print("第二轮对话:帮我用三句话介绍一下泉州。 ")
    result = await Runner.run(main_agent,"帮我用三句话介绍一下泉州。 ")
    print(result.final_output)
    print("第三轮对话:泉州今天天气怎么样？ ")
    result = await Runner.run(main_agent,"泉州今天天气怎么样？ ")
    print(result.final_output)

if __name__=="__main__":
    asyncio.run(LLM_Chat())

